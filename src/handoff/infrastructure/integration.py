"""Install/remove HandOff's Claude hooks without replacing other user settings.

The checkout keeps settings.local.json; private HandOff storage keeps a manifest
of the exact hook groups installed. Locks coordinate installers and byte checks
detect external edits before replacement. No decision documents are changed here.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shlex
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from handoff.domain.errors import SaveConflict, StorageUnavailable, UnsupportedInput

# Install only events handled by our adapter. Stop marks review pending; it does
# not close tasks or automatically execute checks.
EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")


def _canonical(value: Any) -> bytes:
    """Encode hook definitions consistently so ownership hashes are repeatable."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _digest(raw: bytes) -> str:
    """Fingerprint the exact installed definition recorded in the private manifest."""
    return hashlib.sha256(raw).hexdigest()


def _read_json(path: Path) -> tuple[dict[str, Any], bytes | None]:
    """Return parsed settings plus original bytes for later conflict checks.

    An absent file yields an empty object and None; malformed existing content
    is preserved rather than replaced with defaults.
    """
    if path.is_symlink():
        raise UnsupportedInput(f"Integration settings must not be a symlink: {path.name}")
    if not path.exists():
        return {}, None
    raw = path.read_bytes()
    # Refuse settings over 1 MiB before JSON parsing; preserve the existing file.
    if len(raw) > 1_048_576:
        raise UnsupportedInput("Integration settings exceed the supported size limit.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise SaveConflict(
            "Existing integration settings are not valid JSON; preserve and repair them first."
        ) from exc
    if not isinstance(data, dict):
        raise SaveConflict("Existing integration settings must be a JSON object.")
    return data, raw


def _atomic_json(path: Path, value: Any, expected: bytes | None) -> None:
    """Detect ordinary external edits before replacing the settings file.

    Compare against expected bytes before and after writing a temporary file.
    Replacement is atomic, but the comparisons do not lock out unrelated editors.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    current = path.read_bytes() if path.exists() else None
    if current != expected:
        raise SaveConflict(f"{path.name} changed while preparing the integration update.")
    raw = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        if (path.read_bytes() if path.exists() else None) != expected:
            raise SaveConflict(f"{path.name} changed before the integration update could be saved.")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def _locked(state_dir: Path, timeout: float = 5) -> Iterator[None]:
    """Coordinate installers with bounded waiting; byte checks detect unrelated editors.

    Contention past timeout seconds raises StorageUnavailable before any settings
    are read or changed. A monotonic deadline is independent of wall-clock changes.
    """
    import fcntl

    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "integration.lock").open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StorageUnavailable(
                        "Another HandOff installer holds this checkout's integration lock."
                    ) from None
                time.sleep(min(0.02, remaining))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _paths(root: Path, state_dir: Path) -> tuple[Path, Path]:
    """Locate checkout settings and private ownership metadata without following .claude links."""
    root = root.resolve()
    directory = root / ".claude"
    if directory.is_symlink():
        raise UnsupportedInput("The .claude settings directory must not be a symlink.")
    return directory / "settings.local.json", state_dir / "integration-install.json"


def _groups(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate relevant hook containers without discarding unrelated settings."""
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SaveConflict("Existing Claude hooks must be an object; settings were preserved.")
    for event in EVENTS:
        if event in hooks and not isinstance(hooks[event], list):
            raise SaveConflict(f"Existing {event} hooks must be an array; settings were preserved.")
    return hooks


def _diff(expected: Any, actual: Any) -> str:
    """Show how a user-modified hook differs from the definition HandOff installed."""
    before = json.dumps(expected, indent=2, sort_keys=True).splitlines(keepends=True)
    after = json.dumps(actual, indent=2, sort_keys=True).splitlines(keepends=True)
    return "".join(difflib.unified_diff(before, after, fromfile="installed", tofile="current"))


def install(root: Path, state_dir: Path) -> dict[str, Any]:
    """Merge advisory hooks; unchanged owned groups may be safely updated.

    The private manifest is written first so a lost settings-write response can
    be recovered by comparing exact groups on the next invocation.
    """
    root, state_dir = Path(root).resolve(), Path(state_dir).resolve()
    settings_path, manifest_path = _paths(root, state_dir)
    with _locked(state_dir):
        settings, settings_raw = _read_json(settings_path)
        manifest, manifest_raw = _read_json(manifest_path)
        hooks = _groups(settings)
        previous = {item["event"]: item for item in manifest.get("owned", [])}
        # Claude expects a shell command string; quote executable and checkout/state paths.
        command = shlex.join(
            [
                sys.executable,
                # Resolve the installed adapter independently of project files and PYTHONPATH.
                "-E",
                "-P",
                "-m",
                "handoff",
                "--root",
                str(root),
                "--state-dir",
                str(state_dir),
                "hook",
            ]
        )
        owned: list[dict[str, Any]] = []
        manual: list[dict[str, Any]] = []
        added: list[str] = []
        for event in EVENTS:
            # Only replace a group whose exact prior definition we own. Preserve
            # edited/removed groups and report them for manual review instead.
            entry = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
            groups = hooks.setdefault(event, [])
            old = previous.get(event)
            if old:
                original = old["entry"]
                if original in groups:
                    index = groups.index(original)
                    groups[index] = entry
                elif entry in groups:
                    index = groups.index(entry)
                else:
                    index = old.get("index", 0)
                    actual = groups[index] if index < len(groups) else None
                    manual.append(
                        {
                            "event": event,
                            "reason": "Owned hook was edited or removed; preserved.",
                            "diff": _diff(original, actual),
                        }
                    )
                    owned.append(old)
                    continue
            elif entry in groups:
                # An exact independently installed entry is not ours to remove.
                continue
            else:
                index = len(groups)
                groups.append(entry)
                added.append(event)
            owned.append(
                {
                    "event": event,
                    "index": index,
                    "entry": entry,
                    "installed_sha256": _digest(_canonical(entry)),
                }
            )
        next_manifest = {
            "schema_version": 1,
            "settings_path": str(settings_path),
            "installed": not manual,
            "owned": owned,
        }
        # Record intended ownership first; retry can recognize a completed settings
        # write if the process exits before returning its response.
        _atomic_json(manifest_path, next_manifest, manifest_raw)
        _atomic_json(settings_path, settings, settings_raw)
        return {
            "installed": not manual,
            "settings_path": str(settings_path),
            "added": added,
            "manual_review": manual,
        }


def uninstall(root: Path, state_dir: Path) -> dict[str, Any]:
    """Remove unchanged owned groups; leave documents and personal history."""
    settings_path, manifest_path = _paths(Path(root), Path(state_dir))
    with _locked(Path(state_dir)):
        settings, settings_raw = _read_json(settings_path)
        manifest, manifest_raw = _read_json(manifest_path)
        hooks = _groups(settings)
        preserved: list[dict[str, Any]] = []
        removed: list[str] = []
        retained: list[dict[str, Any]] = []
        for item in manifest.get("owned", []):
            # Uninstallation removes exact owned entries, not everything for an event.
            event, entry = item["event"], item["entry"]
            groups = hooks.get(event, [])
            if entry in groups:
                groups.remove(entry)
                removed.append(event)
                if not groups:
                    hooks.pop(event, None)
            else:
                index = item.get("index", 0)
                actual = groups[index] if index < len(groups) else None
                preserved.append(
                    {
                        "event": event,
                        "reason": "User-modified owned hook preserved.",
                        "diff": _diff(entry, actual),
                    }
                )
                retained.append(item)
        if not hooks:
            settings.pop("hooks", None)
        if settings_raw is not None:
            _atomic_json(settings_path, settings, settings_raw)
        if manifest_raw is not None:
            _atomic_json(
                manifest_path, {**manifest, "owned": retained, "installed": False}, manifest_raw
            )
        return {"removed": removed, "manual_review": preserved, "history_preserved": True}
