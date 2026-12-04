"""Read file targets from Codex's native apply_patch input without interpreting shell text."""

from typing import Any

# Bound filesystem path resolution independently of the hook's input-byte limit.
_MAX_PATHS = 256


def patch_paths(event: dict[str, Any]) -> tuple[str, ...]:
    """Extract literal add, delete, update and move paths from a framed local patch."""
    if event.get("tool_name") != "apply_patch" or event.get("tool_target_is_remote"):
        return ()
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return ()
    # The wire grammar uses LF or CRLF. Unicode line separators inside patch
    # contents are text, and must never turn a line of source into a path header.
    lines = command.strip().replace("\r\n", "\n").split("\n")
    # Codex also accepts these three literal wrappers on native patch input.
    if lines[0] in {"<<EOF", "<<'EOF'", '<<"EOF"'} and lines[-1] == "EOF":
        lines = lines[1:-1]
    if (
        len(lines) < 3
        or lines[0].strip() != "*** Begin Patch"
        or lines[-1].strip() != "*** End Patch"
    ):
        return ()

    paths: dict[str, None] = {}
    operation = ""
    allow_move = False
    for index, line in enumerate(lines[1:-1]):
        # Leading spaces in updates mark unchanged content. In add/delete
        # hunks Codex tolerates whitespace around a structural header.
        header = line.rstrip() if operation == "*** Update File" else line.strip()
        if header.startswith("*** Environment ID: "):
            if index == 0 and event.get("tool_target_is_remote") is False:
                continue
            return ()
        marker, separator, path = header.partition(": ")
        if separator and marker in {
            "*** Add File",
            "*** Update File",
            "*** Delete File",
            "*** Move to",
        }:
            if marker == "*** Move to":
                if not allow_move:
                    return ()
            else:
                operation = marker
            allow_move = marker == "*** Update File"
            paths[path] = None
            if len(paths) > _MAX_PATHS or not path:
                return ()
            continue

        allow_move = False
        if operation == "*** Add File" and line.startswith("+"):
            continue
        if operation == "*** Update File" and (
            not line
            or line.startswith((" ", "+", "-", "@@ "))
            or header in {"@@", "*** End of File"}
        ):
            continue
        return ()
    return tuple(paths)
