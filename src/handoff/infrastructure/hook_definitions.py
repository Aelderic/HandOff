"""Project configuration for the supported coding-agent hook protocols."""

import os
import shlex
import sys
from enum import StrEnum
from pathlib import Path
from typing import Any


class Agent(StrEnum):
    claude = "claude"
    codex = "codex"
    gemini = "gemini"
    copilot = "copilot"


NATIVE_EVENTS: dict[str, dict[str, str]] = {
    Agent.claude: {"start": "SessionStart", "before": "PreToolUse"},
    Agent.codex: {"start": "SessionStart", "before": "PreToolUse", "compact": "PostCompact"},
    Agent.gemini: {
        "start": "SessionStart",
        "after": "AfterTool",
        "before": "BeforeTool",
        "compact": "PreCompress",
    },
    Agent.copilot: {
        "start": "sessionStart",
        "after": "postToolUse",
        "before": "preToolUse",
        "compact": "preCompact",
    },
}

SETTINGS_PATHS = {
    Agent.claude: ".claude/settings.local.json",
    Agent.codex: ".codex/hooks.json",
    Agent.gemini: ".gemini/settings.json",
    Agent.copilot: ".github/hooks/handoff.json",
}

CODEX_ACTIVATION = (
    "Open the trusted checkout in local Codex. Use /hooks to review and trust the HandOff "
    "commands, then start a new session."
)


def legacy_entries(root: Path, state_dir: Path) -> dict[str, Any]:
    """Pin the task-based Claude adapter and its private storage to this install."""
    args = ["-E", "-P", "-m", "handoff", "--root", str(root), "--state-dir", str(state_dir), "hook"]
    if os.name == "nt":
        command = {"command": sys.executable, "args": args}
    else:
        command = {"command": shlex.join([sys.executable, *args])}
    group = {"hooks": [{"type": "command", "timeout": 5, **command}]}
    return dict.fromkeys(("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"), group)


def native_entries(agent: Agent, guard: bool) -> dict[str, Any]:
    """Build only the events supported by the host, using repo-portable commands."""
    result: dict[str, Any] = {}
    for phase, event in NATIVE_EVENTS[agent].items():
        if phase == "before" and agent in {Agent.gemini, Agent.copilot} and not guard:
            continue
        args = ["agent", "hook", agent.value, phase]
        if guard and phase == "before":
            args.append("--guard")
        if agent is Agent.copilot:
            result[event] = {
                "type": "command",
                "exec": "handoff",
                "args": args,
                "cwd": ".",
                "timeoutSec": 5,
            }
            if phase in {"before", "after"}:
                result[event]["matcher"] = "edit|create"
        elif agent in {Agent.claude, Agent.codex}:
            hook = {"type": "command", "command": " ".join(["handoff", *args]), "timeout": 5}
            result[event] = {"hooks": [hook]}
            if phase == "before":
                result[event]["matcher"] = (
                    "^apply_patch$" if agent is Agent.codex else "Edit|Write|NotebookEdit"
                )
        else:
            # Gemini runs command hooks in its workspace directory. This command
            # contains only fixed tokens and needs no platform-specific quoting.
            result[event] = {
                "hooks": [
                    {
                        "name": f"handoff-{phase}",
                        "type": "command",
                        "command": " ".join(["handoff", *args]),
                        "timeout": 5000,
                    }
                ]
            }
            if phase in {"before", "after"}:
                result[event]["matcher"] = "^(write_file|replace)$"
    return result
