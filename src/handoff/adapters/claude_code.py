"""Advisory main-conversation Claude Code hooks.

Read one host event, prepare bounded guidance or mark review pending, and return
the host's JSON response shape. Do not start tasks, execute checks or close work.
Protocol reference: https://code.claude.com/docs/en/hooks (reviewed 2026-10-20).
Contract fixtures exercise this adapter; they are not live-host delivery evidence.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from handoff.adapters.hook_io import HookDeadline, HookInputError, deadline, read_event
from handoff.domain.errors import HandOffError

# Match HandOff's brief ceiling. This is a product byte limit, not a model token limit.
MAX_CONTEXT_BYTES = 8_000
# Support only these main-conversation events; other host protocols need explicit handling.
SUPPORTED_EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
# Keep unknown tools conservative: namespaced/MCP tools may have arbitrary effects.
READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}


def _context(event_name: str, text: str) -> dict[str, Any]:
    """Wrap bounded brief text in the host response shape; never truncate it."""
    if len(text.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise HookInputError("Prepared guidance exceeds the supported delivery cap.")
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}


def _event_paths(event: dict[str, Any], root: Path) -> list[str] | None:
    """Return one project-relative edit path, or None when scope is uncertain.

    Only supported structured tool arguments establish a path. Shell text is not
    parsed as an edit manifest, and paths resolving outside the checkout are refused.
    """
    if event.get("tool_name") not in {"Edit", "Write", "NotebookEdit"}:
        return None
    args = event.get("tool_input", {})
    value = args.get("file_path", args.get("notebook_path"))
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        relative = candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    if relative == Path("."):
        return None
    return [relative.as_posix()]


def _validate_event_fields(event: dict[str, Any]) -> str:
    """Check the host fields without storage access and return the event name."""
    name = event.get("hook_event_name")
    if not isinstance(name, str) or name not in SUPPORTED_EVENTS:
        raise HookInputError(f"Unsupported hook event: {name!r}.")
    for field in ("session_id", "cwd"):
        if not isinstance(event.get(field), str) or not event[field] or len(event[field]) > 4096:
            raise HookInputError(f"A bounded {field} string is required.")
    # Subagent tool hooks also fire in Claude Code. Their contexts and deliveries
    # are deliberately outside the first adapter's supported main conversation.
    if event.get("agent_id") or event.get("agent_type"):
        raise HookInputError(
            "Subagent activity requires explicit review; automatic context is unsupported."
        )
    if name == "UserPromptSubmit" and not isinstance(event.get("prompt"), str):
        raise HookInputError("UserPromptSubmit requires a prompt string.")
    if name == "SessionStart":
        source = event.get("source")
        if not isinstance(source, str) or source not in {
            "startup",
            "resume",
            "clear",
            "compact",
            "fork",
        }:
            raise HookInputError("SessionStart requires a supported source.")
    if name == "PostToolUse":
        if not isinstance(event.get("tool_name"), str) or not isinstance(
            event.get("tool_input"), dict
        ):
            raise HookInputError("PostToolUse requires tool_name and tool_input.")
        if not isinstance(event.get("tool_use_id"), str) or not event["tool_use_id"]:
            raise HookInputError("PostToolUse requires a tool_use_id.")
    return name


def handle_event(
    app: Any, event: dict[str, Any], delivery_receipts: list[tuple[str, str]] | None = None
) -> dict[str, Any]:
    """Translate a host event into response JSON using the supplied App.

    A supplied delivery_receipts list collects (brief ID, text hash) pairs for
    the caller to record after output succeeds. This function may prepare guidance
    or mark review pending, but never executes checks or closes a task.
    """
    name = _validate_event_fields(event)
    root = Path(app.root).resolve()
    try:
        # relative_to raises instead of accepting a similar-looking path prefix.
        Path(event["cwd"]).resolve().relative_to(root)
    except (OSError, ValueError) as exc:
        raise HookInputError("Hook cwd is outside the registered checkout.") from exc
    task = app.active_task()
    if task is None:
        if name == "Stop" or (name == "PostToolUse" and event["tool_name"] in READ_ONLY_TOOLS):
            return {}
        return _context(
            name,
            "HandOff has no active task. Start one explicitly with `handoff task start` to capture a baseline and prepare reviewed project guidance.",
        )
    # Tie guidance to this conversation. SessionStart advances the context counter
    # so earlier briefs are history, not assumed guidance for the new context.
    app.bind_session(event["session_id"], reset=name == "SessionStart")
    if name == "Stop":
        # Stop ends one assistant response. Task closure remains a user action,
        # and returning context here could start another response in the host.
        app.mark_pending("Stop", event_id=event.get("event_id"))
        return {}
    paths = None
    if name == "PostToolUse":
        paths = _event_paths(event, root)
        observation = app.mark_pending("PostToolUse", event_id=event["tool_use_id"], paths=paths)
        # Reads still leave an advisory observation for later review, without
        # injecting the unsupported-tool warning after harmless file inspection.
        if observation.get("duplicate") or event["tool_name"] in READ_ONLY_TOOLS:
            return {}
        if paths is None:
            return _context(
                name,
                "HandOff review is pending after broad or unsupported tool activity. Run `handoff review` for an authoritative project comparison.",
            )
    # A bounded supplement cannot establish full-project coverage or freshness;
    # those claims require an explicit project preparation or review capture.
    brief = app.prepare_task(
        kind="brief_inputs", paths=paths, reuse_returned=name == "UserPromptSubmit"
    )
    if brief.get("delivery_state") == "adapter_returned":
        return {}
    text = brief["text"]
    result = _context(name, text)
    brief_id = brief["brief_id"]
    if delivery_receipts is not None:
        # Queue the observation only. run_hook records it after successful output,
        # so a broken pipe cannot be mistaken for a confirmed adapter return.
        delivery_receipts.append((brief_id, hashlib.sha256(text.encode()).hexdigest()))
    return result


def run_hook(
    app: Any = None,
    stdin: TextIO | BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    deadline_seconds: float = 4.0,
    *,
    app_factory: Callable[[], Any] | None = None,
) -> int:
    """Read a host event, emit one JSON response and return exit code zero.

    Expected input/application failures become advisory diagnostics on stderr
    and in systemMessage. Uncaught programming or output errors still propagate.
    Streams default to the process streams and can be supplied by contract tests.

    The four-second default bounds application work; it is a chosen local budget,
    not a universal host timeout. The CLI supplies app_factory so construction
    and lock waits share that budget.
    Receipt recording uses the remaining time after the single response is flushed;
    a late receipt stays unconfirmed instead of emitting a second JSON response.
    """
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    expires_at = time.monotonic() + deadline_seconds
    deliveries: list[tuple[str, str]] = []
    try:
        with deadline(deadline_seconds):
            event = read_event(stdin)
            # Reject invalid fields before setup can create storage or recover runs.
            _validate_event_fields(event)
            if app_factory is not None:
                app = app_factory()
            result = handle_event(app, event, deliveries)
    except (HandOffError, HookInputError, HookDeadline) as exc:
        deliveries.clear()
        code = exc.code if isinstance(exc, HandOffError) else "degraded_hook"
        # Do not log prompt text, transcript paths, source or arbitrary exception
        # payloads. Expected errors remain actionable in the explicit CLI.
        stderr.write(
            f"HandOff: {code}; automatic guidance unavailable. Run handoff prepare or handoff review.\n"
        )
        result = {
            "systemMessage": f"HandOff guidance degraded ({code}); explicit preparation or review is required."
        }
    # Do not interrupt a response halfway through JSON transport with our alarm.
    # The host still owns its process timeout, including interpreter startup and I/O.
    stdout.write(json.dumps(result) + "\n")
    stdout.flush()
    # A broken pipe leaves the prepared artifact intact but delivery unconfirmed.
    if deliveries:
        try:
            remaining = expires_at - time.monotonic()
            if remaining <= 0:
                raise HookDeadline("No hook budget remains for delivery recording.")
            with deadline(remaining):
                for brief_id, text_hash in deliveries:
                    app.record_delivery(brief_id, "adapter_returned", text_hash)
        except (HandOffError, HookDeadline):
            stderr.write(
                "HandOff: delivery_unconfirmed; response returned but its delivery receipt could not be saved. Run handoff review.\n"
            )
    return 0
