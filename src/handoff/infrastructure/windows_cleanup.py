"""Delete private cache trees while pinning their directory names on Windows."""

import sys

if sys.platform == "win32":
    from collections.abc import Iterator
    from contextlib import ExitStack, contextmanager
    from pathlib import Path

    import pywintypes
    import win32con
    import win32file

    from handoff.domain.errors import UnsupportedInput

    @contextmanager
    def _pin_directory(path: Path) -> Iterator[None]:
        # Deny both write and delete sharing to keep this directory from changing
        # reparse state or being replaced while its children are enumerated.
        try:
            handle = win32file.CreateFile(
                str(path),
                win32con.GENERIC_READ,
                win32con.FILE_SHARE_READ,
                None,
                win32con.OPEN_EXISTING,
                win32file.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            try:
                attrs = win32file.GetFileInformationByHandle(handle)[0]
                if (
                    attrs & win32con.FILE_ATTRIBUTE_REPARSE_POINT
                    or not attrs & win32con.FILE_ATTRIBUTE_DIRECTORY
                ):
                    raise UnsupportedInput(
                        "Refusing to descend into a linked or replaced state directory."
                    )
                yield
            finally:
                handle.Close()
        except pywintypes.error as exc:
            raise OSError(str(exc)) from exc

    def _remove_directory(path: Path) -> None:
        with _pin_directory(path):
            for child in path.iterdir():
                attrs = child.lstat().st_file_attributes
                if attrs & win32con.FILE_ATTRIBUTE_DIRECTORY:
                    if attrs & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
                        child.rmdir()
                    else:
                        _remove_directory(child)
                else:
                    child.unlink()
        # rmdir only acts on this name. It never follows a substitute junction.
        path.rmdir()

    def remove_tree(root: Path, relative: Path) -> None:
        with ExitStack() as pins:
            parent = root
            pins.enter_context(_pin_directory(parent))
            for part in relative.parts[:-1]:
                parent = parent / part
                pins.enter_context(_pin_directory(parent))
            _remove_directory(parent / relative.name)
