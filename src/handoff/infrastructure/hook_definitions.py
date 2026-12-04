"""Project configuration for the supported coding-agent hook protocols."""

import os
import shlex
import sys
from enum import StrEnum
from pathlib import Path
from typing import Any


class Agent(StrEnum):
    claude = "claude"
    gemini = "gemini"
    copilot = "copilot"


SETTINGS_PATHS = {
    Agent.claude: ".claude/settings.local.json",
    Agent.gemini: ".gemini/settings.json",
    Agent.copilot: ".github/hooks/handoff.json",
}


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
    if agent is Agent.claude:
        events = {"SessionStart": "start", "PreToolUse": "before"}
    elif agent is Agent.gemini:
        events = {"SessionStart": "start", "AfterTool": "after"}
        if guard:
            events["BeforeTool"] = "before"
    else:
        events = {"sessionStart": "start", "postToolUse": "after"}
        if guard:
            events["preToolUse"] = "before"

    result: dict[str, Any] = {}
    for event, phase in events.items():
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
            if phase != "start":
                result[event]["matcher"] = "edit|create"
        elif agent is Agent.claude:
            hook = {"type": "command", "command": " ".join(["handoff", *args]), "timeout": 5}
            result[event] = {"hooks": [hook]}
            if phase == "before":
                result[event]["matcher"] = "Edit|Write|NotebookEdit"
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
            if phase != "start":
                result[event]["matcher"] = "^(write_file|replace)$"
    return result
