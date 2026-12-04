"""Capture project files and retain their exact contents in a local object store.

A snapshot inventory links each project path to saved bytes by hash. Capture
limits and repeat scans reject unsupported or visibly unstable inputs. Database
persistence of the returned inventory belongs to the application layer.
"""

import os
import stat
from pathlib import Path
from typing import Any

from handoff.domain.errors import StorageUnavailable, UnsupportedInput, WorkspaceChanged
from handoff.domain.paths import compile_patterns
from handoff.infrastructure.common import atomic_write, digest, fingerprint, now, open_regular
from handoff.infrastructure.git import Checkout, safe_path

# Omit generated/dependency files and common private inputs. This list is a capture
# boundary, not a guarantee that every possible secret filename is recognized.
DEFAULT_EXCLUSIONS = [
    ".git/**",
    "**/.git/**",
    ".venv/**",
    "**/.venv/**",
    "venv/**",
    "**/venv/**",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    "**/.hypothesis/**",
    "**/node_modules/**",
    "dist/**",
    "build/**",
    "**/*.egg-info/**",
    ".env",
    ".env.*",
    ".claude/settings.local.json",
    "**/.claude/settings.local.json",
    "**/.gemini/settings.json",
    "**/.env",
    "**/.env.*",
    ".aws/**",
    ".ssh/**",
    "**/*.pem",
    "**/*.key",
    ".local-state/**",
    ".DS_Store",
    ".coverage",
]
# Per-file, total-byte and file-count ceilings prevent oversized captures. They
# are supported limits for this implementation, not a claim about ideal project size.
DEFAULT_POLICY: dict[str, Any] = {
    "schema_version": 1,
    "exclude_patterns": DEFAULT_EXCLUSIONS,
    "max_file_bytes": 2 * 1024 * 1024,
    "max_total_bytes": 50 * 1024 * 1024,
    "max_files": 5000,
}


class ObjectStore:
    """Save file contents by hash, reusing an object for identical bytes.

    Original project paths live in snapshot inventories, not object filenames.
    """

    def __init__(self, root: Path):
        """Create the private directory containing retained content objects."""
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, sha256: str) -> Path:
        """Map a validated content hash to its local storage path."""
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise StorageUnavailable("Invalid object digest.")
        # Fan out objects by hash prefix instead of placing every file in one directory.
        return self.root / sha256[:2] / sha256[2:]

    def put(self, raw: bytes) -> str:
        """Store or verify exact bytes and return their SHA-256 object key."""
        key = digest(raw)
        path = self._path(key)
        if not path.exists():
            atomic_write(path, raw, 0o400)
        if digest(path.read_bytes()) != key:
            raise StorageUnavailable(
                "A content object failed integrity validation.", {"sha256": key}
            )
        return key

    def get(self, key: str) -> bytes:
        """Verify retained bytes on read rather than trusting their storage filename."""
        try:
            raw = self._path(key).read_bytes()
        except OSError as exc:
            raise StorageUnavailable(
                "A retained content object is unavailable.", {"sha256": key}
            ) from exc
        if digest(raw) != key:
            raise StorageUnavailable("A retained content object has changed.", {"sha256": key})
        return raw

    def materialize(self, snapshot: dict[str, Any], destination: Path) -> None:
        """Create writable copies; editing a run must never alter a retained object."""
        destination.mkdir(parents=True, exist_ok=True)
        for entry in snapshot["files"]:
            path = safe_path(destination, entry["path"])
            atomic_write(path, self.get(entry["sha256"]), 0o700 if entry["executable"] else 0o600)


def read_regular(root: Path, relative: str, max_bytes: int) -> tuple[bytes, bool] | None:
    """Return (raw bytes, executable flag), or None when the path is missing.

    Metadata is checked again on the opened descriptor because the path may
    change between inspection and open. Unsupported types and limits fail explicitly.
    """
    path = safe_path(root, relative)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise UnsupportedInput(
                "Only regular files can be captured; submodules are unsupported.",
                {"path": relative},
            )
        if info.st_size > max_bytes:
            raise UnsupportedInput(
                "An input exceeds the file size limit.", {"path": relative, "limit": max_bytes}
            )
        with open_regular(path, info) as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes or not stat.S_ISREG(opened.st_mode):
            raise UnsupportedInput(
                "An input changed type or exceeded its size limit.", {"path": relative}
            )
        # The manifest records any execute bit, rather than every local permission bit.
        # Windows derives execute flags from the path extension, which fstat cannot see.
        mode = info.st_mode if os.name == "nt" else opened.st_mode
        return raw, bool(mode & 0o111)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnsupportedInput("An input could not be safely read.", {"path": relative}) from exc


def capture_snapshot(
    checkout: Checkout,
    objects: ObjectStore,
    *,
    kind: str = "project",
    policy: dict[str, Any] | None = None,
    baseline_paths: list[str] | None = None,
    decision_dirs: tuple[str, ...] = ("docs/decisions",),
    attempts: int = 3,
) -> dict[str, Any]:
    """Capture eligible project files, retrying ordinary concurrent edits.

    Input is a registered checkout plus its capture policy; output is a manifest
    and descriptive observation metadata, with file bytes retained in objects.
    brief_inputs limits collection to configured decisions and configuration.
    Two matching scans detect common races, not a filesystem-wide transaction.
    attempts bounds retries (three by default). Content identity excludes
    observation time, branch and HEAD; capture is not limited to declared task paths.
    """
    if kind not in {"project", "brief_inputs"}:
        raise UnsupportedInput("Unknown snapshot kind.")
    policy = dict(policy or DEFAULT_POLICY)
    exclusions = compile_patterns(policy["exclude_patterns"])
    unobserved: list[str] = []
    prefixes = (".handoff/config.toml", *decision_dirs) if kind == "brief_inputs" else ()

    def scan() -> list[dict[str, Any]]:
        """Read eligible files, retain their bytes, and return the sorted inventory."""
        # A new ignore rule must not hide changes to an earlier baseline input.
        paths = set(checkout.paths(*prefixes)) | set(baseline_paths or [])
        submodules = checkout.submodules(*prefixes)
        entries: list[dict[str, Any]] = []
        total = 0
        for relative in sorted(paths):
            if exclusions.match_file(relative):
                # Explicit policy removal means unobserved, not file deletion.
                if relative in (baseline_paths or []) and relative not in unobserved:
                    unobserved.append(relative)
                continue
            if (
                kind == "brief_inputs"
                and relative != ".handoff/config.toml"
                and not any(
                    relative.startswith(f"{directory}/") and relative.endswith(".md")
                    for directory in decision_dirs
                )
            ):
                # Hook guidance needs configuration and decisions, not a source-code copy.
                continue
            if relative in submodules:
                raise UnsupportedInput(
                    "Submodules are unsupported captured inputs.", {"path": relative}
                )
            item = read_regular(checkout.root, relative, policy["max_file_bytes"])
            if item is None:
                continue
            raw, executable = item
            total += len(raw)
            if total > policy["max_total_bytes"] or len(entries) >= policy["max_files"]:
                raise UnsupportedInput(
                    "The declared project exceeds capture limits.", {"policy": policy}
                )
            entries.append(
                {
                    "path": relative,
                    # Store bytes now; the application saves this inventory separately.
                    "sha256": objects.put(raw),
                    "size": len(raw),
                    "executable": executable,
                }
            )
        return entries

    # Read twice and inspect Git state around both scans. Matching results detect
    # common concurrent edits, but do not lock the filesystem against all writers.
    for _ in range(attempts):
        before = checkout.state()
        first = scan()
        second = scan()
        after = checkout.state()
        if first == second and before == after:
            # Content identity excludes time/HEAD: identical captured inputs can
            # reuse a snapshot ID while each caller retains its own observation.
            manifest = {
                "schema_version": 1,
                "kind": kind,
                "capture_policy_digest": fingerprint(policy),
                "files": first,
            }
            return {
                **manifest,
                "snapshot_id": fingerprint(manifest),
                "capture_policy": policy,
                "metadata": {**after, "checkout_id": checkout.identity, "captured_at": now()},
                "unobserved": sorted(unobserved),
            }
    raise WorkspaceChanged("Project inputs changed during capture. Retry after edits settle.")
