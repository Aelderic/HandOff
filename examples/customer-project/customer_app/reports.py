"""Example reporting code, separate from HandOff's own implementation.

The demo declares this file first, then deliberately expands into importer.py to
show why actual changed paths can need guidance absent from the original brief.
"""

from collections.abc import Iterable, Mapping


def imported_count(customers: Iterable[Mapping[str, str]]) -> int:
    """Consume customer rows once and return their count without interpreting IDs."""
    # Counting yielded rows also works for generators; no intermediate list is needed.
    return sum(1 for _ in customers)
