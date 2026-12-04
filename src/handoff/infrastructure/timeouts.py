"""Keep independent blocking operations within an enclosing caller's time budget."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_expires: ContextVar[float | None] = ContextVar("handoff_deadline", default=None)


class DeadlineExceeded(BaseException):
    """Cancel the operation across regular error handlers while unwinding its resources."""


def remaining_timeout(maximum: float) -> float:
    """Use the operation's normal timeout unless the caller has less time left."""
    expires = _expires.get()
    if expires is None:
        return maximum
    remaining = expires - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded
    return min(maximum, remaining)


@contextmanager
def time_budget(seconds: float) -> Iterator[None]:
    """Apply a cooperative deadline to blocking calls in the current context."""
    token = _expires.set(time.monotonic() + remaining_timeout(seconds))
    try:
        yield
    finally:
        _expires.reset(token)
