"""Make `python -m handoff` use the same entry point as the installed command."""

from handoff.cli import main

# Delegate argument parsing and exit handling to the installed CLI's entry point.
main()
