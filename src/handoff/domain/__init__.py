"""Pure project policy, selection and evidence calculations.

Functions consume captured records rather than reading a live checkout, so CLI,
browser and hook callers can share the same deterministic rules.
"""
