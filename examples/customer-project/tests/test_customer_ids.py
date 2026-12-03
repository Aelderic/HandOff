"""Customer identifiers with different spelling must remain distinct."""

import io
import unittest

from customer_app.importer import load_customers


# Inherit unittest's assertion methods; methods named test_* are test cases.
class CustomerIDTests(unittest.TestCase):
    def test_preserves_leading_zeros(self) -> None:
        # StringIO supplies file-like CSV input without creating a file on disk.
        # These IDs represent different customers despite having the same numeric value.
        rows = load_customers(io.StringIO("customer_id,name\n00123,Ada\n123,Grace\n"))
        # List equality checks both the exact spelling and the original row order.
        self.assertEqual([row["customer_id"] for row in rows], ["00123", "123"])
        # A set removes duplicates: two entries confirm the IDs have not collapsed.
        self.assertEqual(len({row["customer_id"] for row in rows}), 2)
        # Check the type separately: distinct numeric values would still violate the rule.
        self.assertTrue(all(isinstance(row["customer_id"], str) for row in rows))
