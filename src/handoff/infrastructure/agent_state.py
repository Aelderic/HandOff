"""Keep a native agent's private policy location out of shareable hook definitions."""

import os
from pathlib import Path

from handoff.domain.errors import SaveConflict
from handoff.infrastructure.git import Checkout
from handoff.infrastructure.hook_definitions import Agent


def _key(checkout: Checkout, provider: str) -> str:
    # Local Git config is shared by linked worktrees. The registered checkout
    # identity includes its worktree-specific root and Git metadata directory.
    return f"handoff.{checkout.identity}.{Agent(provider).value}-state"


def get_agent_state(checkout: Checkout, provider: str) -> Path | None:
    """Read only this repository's private Git config, ignoring includes and globals."""
    raw = checkout.git(
        "config",
        "--local",
        "--no-includes",
        "--null",
        "--default",
        "",
        "--get",
        _key(checkout, provider),
    )
    value = os.fsdecode(raw.removesuffix(b"\0"))
    if not value:
        return None
    location = Path(value)
    if (
        not location.is_absolute()
        or location.resolve() != location
        or checkout.root.is_relative_to(location)
    ):
        raise SaveConflict("The checkout's saved native hook state directory is invalid.")
    return location


def set_agent_state(checkout: Checkout, agent: Agent, location: Path | None) -> None:
    """Called under the checkout installer lock before enabling or after removing hooks."""
    key = _key(checkout, agent.value)
    if location is None:
        checkout.git("config", "--local", "--no-includes", "--unset-all", key)
    else:
        checkout.git("config", "--local", "--no-includes", "--replace-all", key, str(location))
