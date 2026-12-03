"""Read customer identifiers as labels, including their leading zeros."""

# DictReader maps header names to text values; no third-party parser is needed.
import csv
from typing import TextIO  # Describes an open text stream; it does not open a file.


def load_customers(source: TextIO) -> list[dict[str, str]]:
    """Read CSV text and preserve its selected customer_id/name field values.

    Missing required headers raise ValueError; complete data rows are assumed.
    Extra columns are allowed but omitted from the returned dictionaries.
    Values are copied as text: converting "00123" to an integer and back would
    produce "123", incorrectly merging two distinct customer identifiers.
    """
    # source is an open text stream, not a filename. The first CSV row supplies
    # the dictionary keys; subsequent rows supply string values for those keys.
    # Require both headers regardless of their order, then select only those fields.
    reader = csv.DictReader(source)
    if reader.fieldnames is None or not {"customer_id", "name"}.issubset(reader.fieldnames):
        raise ValueError("CSV requires customer_id and name columns")
    return [{"customer_id": row["customer_id"], "name": row["name"]} for row in reader]
