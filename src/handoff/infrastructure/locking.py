"""Nonblocking shared/exclusive locks released by the kernel on process exit."""

import os
import sys
from pathlib import Path

if sys.platform == "win32":
    import errno
    import msvcrt

    import pywintypes
    import win32con
    import win32file
    import winerror

    def create_lease(path: Path) -> int:
        """Keep a lease open without preventing deletion of its private state directory."""
        try:
            handle = win32file.CreateFile(
                str(path),
                win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None,
                win32con.CREATE_NEW,
                win32con.FILE_ATTRIBUTE_NORMAL,
                None,
            )
        except pywintypes.error as exc:
            raise OSError(str(exc)) from exc
        return msvcrt.open_osfhandle(handle.Detach(), os.O_RDWR | os.O_BINARY)

    def try_lock(descriptor: int, *, shared: bool = False) -> None:
        flags = win32con.LOCKFILE_FAIL_IMMEDIATELY
        if not shared:
            flags |= win32con.LOCKFILE_EXCLUSIVE_LOCK
        try:
            # Offset zero, length one. Windows permits locks beyond the end of an empty file.
            win32file.LockFileEx(
                msvcrt.get_osfhandle(descriptor), flags, 1, 0, pywintypes.OVERLAPPED()
            )
        except pywintypes.error as exc:
            if exc.winerror == winerror.ERROR_LOCK_VIOLATION:
                raise BlockingIOError(errno.EAGAIN, "File is locked") from exc
            raise OSError(str(exc)) from exc

    def unlock(descriptor: int) -> None:
        try:
            win32file.UnlockFileEx(msvcrt.get_osfhandle(descriptor), 1, 0, pywintypes.OVERLAPPED())
        except pywintypes.error as exc:
            raise OSError(str(exc)) from exc

else:
    import fcntl

    def create_lease(path: Path) -> int:
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

    def try_lock(descriptor: int, *, shared: bool = False) -> None:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)

    def unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
