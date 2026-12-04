"""Serve project decisions through the native command-hook protocol of each CLI."""

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from handoff.adapters.codex_patch import patch_paths
from handoff.adapters.guidance_cache import delivery_context
from handoff.adapters.hook_io import HookDeadline, deadline, read_event
from handoff.application.agent_guidance import Guidance, lookup_guidance
from handoff.domain.models import validate_relative_path
from handoff.infrastructure.git import register
from handoff.infrastructure.hook_definitions import NATIVE_EVENTS

_EDIT_PATHS = {
    "claude": {"Edit": "file_path", "Write": "file_path", "NotebookEdit": "notebook_path"},
    "gemini": {"write_file": "file_path", "replace": "file_path"},
    "copilot": {"edit": "path", "create": "path"},
}


def _text(value: object) -> str:
    """Accept bounded host identifiers and paths without control characters."""
    return (
        value if isinstance(value, str) and 0 < len(value) <= 4096 and value.isprintable() else ""
    )


def _edit_path(provider: str, event: dict[str, Any], cwd: Path, root: Path) -> str | None:
    copilot = provider == "copilot"
    tool = event.get("toolName" if copilot else "tool_name")
    if not isinstance(tool, str) or tool not in _EDIT_PATHS[provider]:
        return None
    args = event.get("toolArgs" if copilot else "tool_input")
    if copilot and isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        return None
    return _relative_path(args.get(_EDIT_PATHS[provider][tool]), cwd, root)


def _relative_path(value: object, cwd: Path, root: Path) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    candidate = cwd / raw
    if candidate.drive.casefold() != root.drive.casefold():
        return None
    try:
        return validate_relative_path(candidate.resolve().relative_to(root).as_posix())
    except (OSError, RuntimeError, ValueError):
        # A missing relation, unsupported spelling or symlink loop excludes only
        # that target. Other files in a multi-file patch can still have guidance.
        return None


def _guidance(
    provider: str,
    phase: str,
    event: dict[str, Any],
    root: Path,
    state_dir: Path | None,
    guard: bool,
) -> tuple[str, Guidance] | None:
    expected = NATIVE_EVENTS.get(provider, {}).get(phase)
    if not expected:
        return None
    if provider == "copilot":
        # Our installation uses native camelCase callbacks, never the VS Code alias format.
        if "hook_event_name" in event or (phase == "start" and not _text(event.get("source"))):
            return None
        session = _text(event.get("sessionId"))
    else:
        if event.get("hook_event_name") != expected or event.get("mcp_context"):
            return None
        # Copilot can also load .claude/settings.local.json. Its compatibility
        # payload omits this standard Claude field. Never open the transcript.
        if provider == "claude" and "transcript_path" not in event:
            return None
        session = _text(event.get("session_id"))
        if agent := _text(event.get("agent_id")):
            # A subagent has its own context even if the host reuses the session ID.
            session = json.dumps([session, agent]) if session else ""

    raw_cwd = _text(event.get("cwd"))
    if not raw_cwd or not Path(raw_cwd).is_absolute():
        return None
    cwd = Path(raw_cwd).resolve()
    if provider == "codex" and phase == "before":
        raw_targets = patch_paths(event)
        if not raw_targets:
            return None
        # Codex runs the hook in the session directory. A patch can also touch
        # siblings elsewhere in that Git worktree, including its decision files.
        checkout = register(root)
        if not cwd.is_relative_to(checkout.root):
            return None
        targets = tuple(
            path
            for raw in raw_targets
            if (path := _relative_path(raw, cwd, checkout.root)) is not None
        )
        if not targets:
            return None
        return session, lookup_guidance(
            checkout.root, targets, state_dir=state_dir, provider=provider, checkout=checkout
        )

    if not cwd.is_relative_to(root):
        return None

    if phase == "compact":
        # The host may summarize away previously delivered project rules. Forget
        # our receipt so the next matching edit can supply current wording again.
        if event.get("trigger") not in ("manual", "auto"):
            return None
        return session, Guidance()

    path = None
    if phase != "start":
        if phase == "before" and provider != "claude" and not guard:
            return None
        if phase == "after":
            result = event.get("toolResult" if provider == "copilot" else "tool_response")
            if not isinstance(result, dict):
                return None
            if provider == "copilot" and result.get("resultType") != "success":
                return None
            if provider == "gemini" and result.get("error") is not None:
                return None
        path = _edit_path(provider, event, cwd, root)
        if path is None:
            return None
        if phase == "before" and provider != "claude" and not path.casefold().endswith(".md"):
            # These two hosts only use pre-edit hooks to review decision sources.
            # Their post-edit hook supplies scoped guidance for ordinary files.
            return None
    try:
        guidance = lookup_guidance(root, path, state_dir=state_dir, provider=provider)
    except (Exception, HookDeadline):
        # A validated start still resets the session's receipts after compaction
        # or a clear, even when the current decision files cannot be read.
        guidance = Guidance()
    return session, guidance


def _response(provider: str, phase: str, context: str, question: str) -> dict[str, Any]:
    """Delegate permissions to the host, apart from an explicit, interactive ask."""
    response: dict[str, Any] = {}
    fields: dict[str, str] = {}
    if question:
        if provider in {"gemini", "codex"}:
            # These pre-tool events can display a warning but cannot request approval.
            response["systemMessage"] = question
        else:
            fields.update(permissionDecision="ask", permissionDecisionReason=question)
    if context:
        fields["additionalContext"] = context
    if provider == "copilot":
        return fields
    if fields:
        if provider in {"claude", "codex"}:
            fields["hookEventName"] = NATIVE_EVENTS[provider][phase]
        response["hookSpecificOutput"] = fields
    return response


def run_native_hook(
    provider: str,
    phase: str,
    root: Path,
    *,
    guard: bool = False,
    state_dir: Path | None = None,
    stdin: TextIO | BinaryIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Return one JSON object. Invalid events and unavailable guidance leave host defaults intact."""
    output = stdout if stdout is not None else sys.stdout
    try:
        with deadline(3.0):
            root = root.resolve()
            event = read_event(stdin)
            advice = _guidance(provider, phase, event, root, state_dir, guard)
    except (Exception, HookDeadline):
        # A crash in a Copilot pre-tool command denies the tool. Never surface
        # arbitrary exception messages here: they can contain source or prompt text.
        advice = None
    if advice is None:
        output.write("{}\n")
        output.flush()
        return 0
    session, guidance = advice
    question = guidance.question if guard and phase == "before" else ""
    if phase == "before" and provider not in {"claude", "codex"}:
        # A guard-only hook must not claim the model saw the matching wording.
        guidance = Guidance()
    with delivery_context(
        root, provider, session, guidance, restart=phase in {"start", "compact"}
    ) as context:
        response = _response(provider, phase, context, question)
        output.write(json.dumps(response) + "\n")
        output.flush()
    return 0
