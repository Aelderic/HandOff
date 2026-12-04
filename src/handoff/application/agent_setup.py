"""Install native decision hooks together with this checkout's private policy location."""

from pathlib import Path
from typing import Any

from handoff.application.context import Workspace, default_state_dir
from handoff.domain.errors import SaveConflict
from handoff.infrastructure.agent_state import get_agent_state, set_agent_state
from handoff.infrastructure.git import register
from handoff.infrastructure.hook_definitions import CODEX_ACTIVATION, Agent
from handoff.infrastructure.integration import (
    agent_configuration,
    agent_settings_root,
    checkout_install_lock,
    has_agent_hooks,
    install,
    owns_agent_hooks,
    uninstall,
)


def configure_agent(
    root: Path, agent: Agent, *, state_dir: Path | None, remove: bool = False, guard: bool = False
) -> dict[str, Any]:
    checkout = register(root)
    source_root = agent_settings_root(checkout, agent)
    with checkout_install_lock(checkout.git_dir):
        pinned = get_agent_state(checkout, agent.value)
        default = default_state_dir(checkout).resolve()
        selected = (state_dir or pinned or default).resolve()
        if pinned is not None and selected != pinned:
            raise SaveConflict(
                "Use this agent's registered state to uninstall it before changing --state-dir."
            )
        if (
            pinned is None
            and selected != default
            and owns_agent_hooks(checkout.root, default, agent)
        ):
            raise SaveConflict(
                "Uninstall the hooks in the default state before moving this agent to a custom directory."
            )
        if remove:
            result = uninstall(checkout.root, selected, agent=agent)
            if pinned and not result["manual_review"] and not has_agent_hooks(source_root, agent):
                set_agent_state(checkout, agent, None)
            if source_root != checkout.root:
                result["next_step"] = (
                    f"Codex project hooks are managed in the main checkout at {source_root}."
                )
            return result
        if source_root != checkout.root:
            status = agent_configuration(checkout, agent)
            if not status["configured"] or status["guard"] != guard:
                command = "handoff agent install codex" + (" --guard" if guard else "")
                raise SaveConflict(
                    f"Codex loads project hooks from the main checkout. Run '{command}' in {source_root}."
                )
        # Workspace verifies that a private directory belongs to this worktree.
        # Pin before enabling hooks: a crash can leave an unused pointer, but an
        # active hook must never fall back to a different capture policy.
        workspace = Workspace(checkout.root, selected)
        if source_root != checkout.root:
            if selected != default and pinned is None:
                set_agent_state(checkout, agent, selected)
            return {
                "installed": True,
                "settings_path": status["settings_path"],
                "added": [],
                "manual_review": [],
                "next_step": CODEX_ACTIVATION,
            }
        result = install(
            workspace.root,
            selected,
            agent=agent,
            guard=guard,
            before_enable=(
                (lambda: set_agent_state(checkout, agent, selected))
                if selected != default and pinned is None
                else None
            ),
        )
        if agent is Agent.codex and result["installed"]:
            result["next_step"] = CODEX_ACTIVATION
        return result
