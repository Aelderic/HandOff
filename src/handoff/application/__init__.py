"""Shared application API for the command line, browser and host adapters."""

from handoff.application.service import App

# Keep one public import path while implementation services live in separate modules.
__all__ = ["App"]
