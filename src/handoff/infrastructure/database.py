"""Short transactions and one application lock for a checkout's private history.

sqlite3 persists records; fcntl coordinates independent local processes.
The threading lock only protects this process's retained lease descriptors.
"""

import fcntl
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from typing import Any

from handoff.domain.errors import StorageUnavailable

# A process may create several App/Database instances for the same checkout.
# Retaining the descriptor here binds the lease to the process, not an object's
# garbage-collection lifetime. Kernel locks are released even after a crash.
# Map (resolved storage directory, PID) to (lease filename, open descriptor).
_OWNER_REGISTRY: dict[tuple[str, int], tuple[str, int]] = {}
_OWNER_REGISTRY_LOCK = threading.Lock()
# Accept only lease names generated from UUID hex, never caller-supplied paths.
_OWNER_NAME = re.compile(r"[0-9a-f]{32}\.lock\Z", re.ASCII)


def _after_fork_child() -> None:
    """Discard inherited lease handles so a child cannot impersonate its parent."""
    global _OWNER_REGISTRY_LOCK
    # flock locks belong to open-file descriptions shared across fork. Close the
    # child's inherited descriptors without LOCK_UN, which would unlock the
    # parent's live lease too. New child work obtains its own independent lease.
    for _, descriptor in _OWNER_REGISTRY.values():
        os.close(descriptor)
    _OWNER_REGISTRY.clear()
    _OWNER_REGISTRY_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_child)


class Database:
    """Open and migrate one checkout's private state directory, never a shared server."""

    def __init__(self, directory: Path):
        """Create local storage and install the initial schema if it is missing."""
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "state.sqlite3"
        with self.lock(), self.connect() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise StorageUnavailable("This history was created by a newer HandOff version.")
            if version == 0:
                migration = files("handoff").joinpath("migrations/001_initial.sql").read_text()
                try:
                    # Publish the schema version only if the entire migration commits.
                    connection.executescript(
                        "BEGIN IMMEDIATE;\n" + migration + "\nPRAGMA user_version=1;\nCOMMIT;"
                    )
                except sqlite3.Error as exc:
                    connection.rollback()
                    raise StorageUnavailable("The initial history migration failed.") from exc

    def _owner_directory(self, *, create: bool = False) -> Path:
        """Locate lease files without following links outside the intended storage."""
        directory = self.directory.absolute()
        for parent in (directory, *directory.parents):
            if parent.is_symlink():
                raise StorageUnavailable("Owner lease storage cannot use symlink parents.")
        owned = directory / "owned"
        if owned.is_symlink():
            raise StorageUnavailable("Owner lease storage cannot be a symlink.")
        if create:
            owned.mkdir(mode=0o700, exist_ok=True)
        if owned.exists() and not owned.is_dir():
            raise StorageUnavailable("Owner lease storage must be a directory.")
        return owned

    def owner_lease(self) -> str:
        """Return a lease filename whose exclusive lock lasts for this process.

        Saved runs refer to this name so recovery can check their owner's liveness
        without relying on a PID that the operating system may later reuse.
        """
        try:
            with _OWNER_REGISTRY_LOCK:
                owned = self._owner_directory(create=True)
                key = (str(self.directory.resolve()), os.getpid())
                if retained := _OWNER_REGISTRY.get(key):
                    name, descriptor = retained
                    path = owned / name
                    held = os.fstat(descriptor)
                    observed = path.lstat()
                    if not stat.S_ISREG(observed.st_mode) or (held.st_dev, held.st_ino) != (
                        observed.st_dev,
                        observed.st_ino,
                    ):
                        raise StorageUnavailable("A live owner lease file was replaced.")
                    return name
                name = uuid.uuid4().hex + ".lock"
                descriptor = os.open(
                    owned / name,
                    os.O_RDWR
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
                try:
                    os.set_inheritable(descriptor, False)
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _OWNER_REGISTRY[key] = (name, descriptor)
                except BaseException:
                    os.close(descriptor)
                    raise
                return name
        except OSError as exc:
            raise StorageUnavailable("A process owner lease could not be established.") from exc

    def owner_alive(self, lease_name: str) -> bool:
        """Return True for a held lease, False for an absent or unlocked lease.

        Invalid names or unsafe storage raise StorageUnavailable rather than
        being mistaken for a dead owner. PID existence cannot establish ownership.
        """
        if not isinstance(lease_name, str) or _OWNER_NAME.fullmatch(lease_name) is None:
            raise StorageUnavailable("Invalid process owner lease filename.")
        descriptor: int | None = None
        try:
            owned = self._owner_directory()
            path = owned / lease_name
            try:
                observed = path.lstat()
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(observed.st_mode):
                raise StorageUnavailable("An owner lease must be a regular file, not a symlink.")
            descriptor = os.open(
                path,
                os.O_RDWR
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NONBLOCK", 0),
            )
            opened = os.fstat(descriptor)
            # A replaced filename is a different lock even if its spelling is unchanged.
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                observed.st_dev,
                observed.st_ino,
            ):
                raise StorageUnavailable("An owner lease changed while being inspected.")
            try:
                # Shared probes do not make an abandoned lease appear owned to
                # another simultaneous probe; live owners hold exclusive locks.
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageUnavailable("A process owner lease could not be inspected.") from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield an operation-owned connection with foreign keys enabled.

        Normal context exit commits; an exception rolls back before closing.
        Workers obtain separate connections instead of sharing one across threads.
        """
        try:
            # SQLite waits up to three seconds for its own transaction locks.
            # This is separate from lock()'s five-second application-operation wait.
            connection = sqlite3.connect(self.path, timeout=3)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=3000")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise StorageUnavailable(
                "Local history could not be read or saved.", {"error": str(exc)}
            ) from exc

    @contextmanager
    def lock(self, timeout: float = 5) -> Iterator[None]:
        """Let one cooperating HandOff operation update this checkout at a time.

        The exclusive state.lock coordinates whole sequences of reads and writes.
        It is separate from SQLite's transaction locks and does not block editors
        from changing project files. Always release it when the with block exits.
        """
        with (self.directory / "state.lock").open("a+b") as stream:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StorageUnavailable(
                            "Another HandOff operation holds this checkout's lock."
                        ) from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Run a parameterized query and return ordinary dictionaries to callers."""
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(sql, parameters)]
