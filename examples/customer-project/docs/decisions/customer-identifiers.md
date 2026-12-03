---
schema_version: 1
id: customer-identifiers
status: accepted
applies_to:
  - "customer_app/importer.py"
checks:
  - preserve-leading-zeros
supersedes: []
---

# Preserve customer identifiers

## Decision

Keep customer identifiers as strings.
Do not remove leading zeros.

## Rationale

"00123" and "123" identify different customers. Numeric coercion merges labels
that the source system treats as distinct, even if converted back to strings.

## Rejected alternative

Convert identifiers to integers for simpler sorting. Sorting convenience does
not justify changing customer identity.

## Revisit when

The upstream contract explicitly changes and a reviewed migration provides an
unambiguous mapping of existing customer identifiers.
