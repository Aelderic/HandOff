"""Inspect local Git checkouts and validate paths used for file capture.

Ask Git for checkout locations rather than assuming .git is a directory; linked
worktrees can use a file there. NUL-separated output preserves unusual filenames.
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from handoff.domain.errors import UnsupportedInput
from handoff.infrastructure.common import fingerprint, is_link


@dataclass(frozen=True)
class Checkout:
    """Resolved local Git identity; a shared remote URL cannot identify a worktree."""

    root: Path
    git_dir: Path
    identity: str

    def git(self, *args: str, check: bool = True) -> bytes:
        """Run bounded Git inspection and return raw output for command-specific parsing."""
        # Each Git inspection is bounded separately; a stalled Git process must
        # not wait indefinitely while the application coordinates other work.
        try:
            result = subprocess.run(
                ["git", "-C", str(self.root), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UnsupportedInput(f"Git is unavailable: {exc}") from exc
        if check and result.returncode:
            raise UnsupportedInput("Git could not inspect this checkout.", {"operation": args[0]})
        return result.stdout

    def state(self) -> dict[str, str | None]:
        """Return descriptive HEAD/branch values; unborn and detached states allow None."""
        # A new repository may have no commit, and detached HEAD has no named branch.
        head = self.git("rev-parse", "--verify", "HEAD", check=False).decode().strip() or None
        branch = self.git("symbolic-ref", "--quiet", "HEAD", check=False).decode().strip() or None
        return {"head": head, "branch": branch}

    def paths(self, *prefixes: str) -> list[str]:
        """Discover working inputs, retaining tracked names even after deletion."""
        # Include tracked paths and nonignored untracked paths; capture filters them later.
        raw = self.git(
            "--literal-pathspecs",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *prefixes,
        )
        try:
            # NUL separates records; spaces and line breaks belong to filenames.
            paths = sorted({p.decode("utf-8", errors="strict") for p in raw.split(b"\0") if p})
        except UnicodeDecodeError as exc:
            raise UnsupportedInput("The input set contains a filename that is not UTF-8.") from exc
        return paths

    def submodules(self, *prefixes: str) -> set[str]:
        """Use index modes so an uninitialized submodule cannot look like a missing file."""
        raw = self.git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", *prefixes)
        try:
            return {
                item.split(b"\t", 1)[1].decode("utf-8")
                for item in raw.split(b"\0")
                if item.startswith(b"160000 ")
            }
        except (UnicodeDecodeError, IndexError) as exc:
            raise UnsupportedInput("Unsupported Git index entry.") from exc


def safe_path(root: Path, relative: str) -> Path:
    """Return a project-relative path after rejecting escapes and symlink components.

    The final file may be absent. Capture uses that absence to compare removals;
    validation does not require resolving through the missing destination.
    """
    p = PurePosixPath(relative)
    if not relative or p.is_absolute() or ".." in p.parts or "\0" in relative:
        raise UnsupportedInput("An input path escapes the registered checkout.", {"path": relative})
    candidate = root
    for part in p.parts:
        if os.name == "nt" and (
            any(ord(c) < 32 or c in '<>:"\\|?*' for c in part)
            or part.endswith((".", " "))
            or PureWindowsPath(part).is_reserved()
        ):
            raise UnsupportedInput(
                "This input path cannot be represented on Windows.", {"path": relative}
            )
        candidate = candidate / part
        if is_link(candidate):
            raise UnsupportedInput("Symlinks are unsupported captured inputs.", {"path": relative})
    return candidate


def register(path: Path) -> Checkout:
    """Identify a checkout by local root and Git directory, distinguishing clones/worktrees."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel", "--absolute-git-dir"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UnsupportedInput("Install Git before registering a checkout.") from exc
    if result.returncode:
        raise UnsupportedInput("This directory is not a Git checkout. Run git init first.")
    # Git's root can contain a newline; obtain each output separately in that rare case.
    root_result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        timeout=15,
        check=True,
    )
    root = Path(os.fsdecode(root_result.stdout.removesuffix(b"\n"))).resolve()
    git_result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        timeout=15,
        check=True,
    )
    git_dir = Path(os.fsdecode(git_result.stdout.removesuffix(b"\n"))).resolve()
    # Local paths distinguish clones and linked worktrees sharing the same remote.
    # Use a shortened hash as the local storage key; it is not a Git commit ID.
    return Checkout(root, git_dir, fingerprint({"root": str(root), "git_dir": str(git_dir)})[:24])
