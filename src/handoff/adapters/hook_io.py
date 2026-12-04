"""Bound the input and execution time of local agent hook processes."""

import json
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO, TextIO

from handoff.infrastructure.timeouts import DeadlineExceeded as HookDeadline
from handoff.infrastructure.timeouts import time_budget

# Local input-size guard: accept at most 1 MiB of UTF-8 event JSON, including prompt text.
MAX_EVENT_BYTES = 1_048_576


class HookInputError(ValueError):
    """The bounded host event does not match a supported input contract."""


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Use a POSIX main-thread alarm or a cooperative budget for blocking I/O."""
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        # Windows has no SIGALRM. Bound the checkout lock, SQLite and Git waits
        # cooperatively; the host retains its own outer process timeout.
        with time_budget(seconds):
            yield
        return

    def expired(_signum: int, _frame: Any) -> None:
        """Interrupt application work so context-manager cleanup can still run."""
        raise HookDeadline("Hook deadline exceeded; run explicit preparation or review.")

    previous_handler = signal.signal(signal.SIGALRM, expired)
    previous_timer: tuple[float, float] = (0, 0)
    try:
        previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def read_event(stream: TextIO | BinaryIO | None = None) -> dict[str, Any]:
    """Read one UTF-8 JSON object from a stream, or raise HookInputError.

    The byte limit is checked after encoding because a character can occupy
    multiple UTF-8 bytes; accepting a bounded character count alone is insufficient.
    """
    # Host pipes carry UTF-8 even when the local terminal uses another encoding.
    source = stream if stream is not None else getattr(sys.stdin, "buffer", sys.stdin)
    try:
        raw = source.read(MAX_EVENT_BYTES + 1)
        if isinstance(raw, bytes):
            size = len(raw)
            raw = raw.decode("utf-8")
        else:
            size = len(raw.encode("utf-8"))
    except UnicodeError as exc:
        raise HookInputError("Hook input must use UTF-8.") from exc
    if size > MAX_EVENT_BYTES:
        raise HookInputError("Hook input exceeds the supported byte limit.")
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise HookInputError("Hook input must be a JSON object.") from exc
    if not isinstance(event, dict):
        raise HookInputError("Hook input must be a JSON object.")
    return event
