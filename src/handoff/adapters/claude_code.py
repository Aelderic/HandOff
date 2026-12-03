"""Advisory main-conversation Claude Code hooks.

Read one host event, prepare bounded guidance or mark review pending, and return
the host's JSON response shape. Do not start tasks, execute checks or close work.
Protocol reference: https://code.claude.com/docs/en/hooks (reviewed 2026-10-20).
Contract fixtures exercise this adapter; they are not live-host delivery evidence.
"""

from __future__ import annotations

# POSIX timers bound CLI hook work; threading keeps signal use on the main thread.
import hashlib
import json
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from handoff.domain.errors import HandOffError

# Local input-size guard: accept at most 1 MiB of UTF-8 event JSON, including prompt text.
MAX_EVENT_BYTES = 1_048_576
# Match HandOff's brief ceiling. This is a product byte limit, not a model token limit.
MAX_CONTEXT_BYTES = 8_000
# Support only these main-conversation events; other host protocols need explicit handling.
SUPPORTED_EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
# Keep unknown tools conservative: namespaced/MCP tools may have arbitrary effects.
READ_ONLY_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}


class HookInputError(ValueError):
    """The bounded host event does not match a supported input contract."""


class HookDeadline(BaseException):
    """Cancel hook work without being swallowed by ordinary I/O/error handlers.

    Like KeyboardInterrupt, this is asynchronous control flow, not an operation's
    recoverable error. Cleanup uses finally; only the hook boundary handles it.
    """


@contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    """Bound POSIX main-thread work, restoring the previous handler/timer settings."""
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        # This fallback cannot enforce a local timer. The supported CLI path runs
        # on a POSIX main thread; the host also controls its own process timeout.
        yield
        return

    def expired(_signum: int, _frame: Any) -> None:
        """Interrupt application work so context-manager cleanup can still run."""
        raise HookDeadline("Hook deadline exceeded; run explicit preparation or review.")

    previous_handler = signal.signal(signal.SIGALRM, expired)
    previous_timer: tuple[float, float] = (0, 0)
    try:
        previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def read_event(stream: TextIO) -> dict[str, Any]:
    """Read one UTF-8 JSON object from a stream, or raise HookInputError.

    The byte limit is checked after encoding because a character can occupy
    multiple UTF-8 bytes; accepting a bounded character count alone is insufficient.
    """
    try:
        raw = stream.read(MAX_EVENT_BYTES + 1)
        size = len(raw.encode("utf-8"))
    except UnicodeError as exc:
        raise HookInputError("Hook input must use UTF-8.") from exc
    if size > MAX_EVENT_BYTES:
        raise HookInputError("Hook input exceeds the supported byte limit.")
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise HookInputError("Hook input must be a JSON object.") from exc
    if not isinstance(event, dict):
        raise HookInputError("Hook input must be a JSON object.")
    return event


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
    brief = app.prepare_task(kind="brief_inputs", paths=paths)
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
    stdin: TextIO | None = None,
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
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    expires_at = time.monotonic() + deadline_seconds
    deliveries: list[tuple[str, str]] = []
    try:
        with _deadline(deadline_seconds):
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
    stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    stdout.flush()
    # A broken pipe leaves the prepared artifact intact but delivery unconfirmed.
    if deliveries:
        try:
            remaining = expires_at - time.monotonic()
            if remaining <= 0:
                raise HookDeadline("No hook budget remains for delivery recording.")
            with _deadline(remaining):
                for brief_id, text_hash in deliveries:
                    app.record_delivery(brief_id, "adapter_returned", text_hash)
        except (HandOffError, HookDeadline):
            stderr.write(
                "HandOff: delivery_unconfirmed; response returned but its delivery receipt could not be saved. Run handoff review.\n"
            )
    return 0
