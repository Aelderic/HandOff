"""Shared JSON, hashing, timestamp and file-write helpers.

Consistent JSON encoding makes the same structured data produce the same hash.
File replacement avoids exposing partially written content to other readers.
"""

import hashlib
import json
import os
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def canonical(value: Any) -> str:
    """Return stable JSON text for persisted payloads and content fingerprints."""
    # Dictionary insertion order must not change request or snapshot identities.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: bytes) -> str:
    """Identify exact bytes with a hexadecimal SHA-256 hash."""
    return hashlib.sha256(value).hexdigest()


def fingerprint(value: Any) -> str:
    """Hash the JSON representation, independent of dictionary insertion order."""
    return digest(canonical(value).encode("utf-8"))


def now() -> str:
    """Return a timezone-aware UTC timestamp for saved observations."""
    return datetime.now(UTC).isoformat()


def is_link(path: Path) -> bool:
    """Treat Windows junctions and other reparse points as links."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Replace a file after writing and syncing its complete replacement bytes.

    A sibling temporary file keeps os.replace on the same filesystem. Callers
    still own writer coordination and any expected-content conflict checks.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".handoff-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        # Readers see the old file or the completed replacement, not a partial write.
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
