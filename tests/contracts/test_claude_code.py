"""Check the supported Claude Code hook protocol without a live coding agent.

A small application double records calls; selected tests use real storage to
exercise deadlines, rollback and delivery records around JSON response output.
"""

import io
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from handoff.adapters.claude_code import (
    HookInputError,
    handle_event,
    read_event,
    run_hook,
)
from handoff.adapters.hook_io import deadline
from handoff.domain.errors import BudgetTooSmall, SessionConflict, StorageUnavailable
from handoff.infrastructure.database import Database


class ApplicationDouble:
    """Record adapter calls without running Git, a verifier, or a real Claude host.

    Implement only the state needed by protocol tests. Real application/session
    behavior is covered separately; this double is not a full App replacement.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.active: dict[str, Any] | None = {"task_id": "task"}
        self.calls: list[tuple[Any, ...]] = []
        self.session: str | None = None
        self.generation = 0
        self.seen: set[tuple[int, str]] = set()

    def active_task(self) -> dict[str, Any] | None:
        return self.active

    def bind_session(self, session_id: str, reset: bool = False) -> dict[str, Any]:
        if self.session not in {None, session_id}:
            raise SessionConflict("Another conversation owns the task.")
        self.session = session_id
        if reset:
            self.generation += 1
        self.calls.append(("bind", session_id, reset))
        return {"context_generation": self.generation}

    def mark_pending(
        self, event: str, event_id: str | None = None, paths: list[str] | None = None
    ) -> dict[str, Any]:
        key = (self.generation, event_id or "")
        duplicate = event_id is not None and key in self.seen
        self.seen.add(key)
        self.calls.append(("pending", event, event_id, paths))
        return {"duplicate": duplicate}

    def prepare_task(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("prepare", kwargs))
        return {
            "brief_id": "brief",
            "text": "Keep customer identifiers as strings.\nDo not remove leading zeros.\n",
        }

    def record_delivery(self, *args: Any) -> dict[str, Any]:
        self.calls.append(("delivery", *args))
        return {}


def event(root: Path, name: str = "UserPromptSubmit", **extras: Any) -> dict[str, Any]:
    """Build one valid host event; tests override fields to exercise each protocol case."""
    return {
        "hook_event_name": name,
        "session_id": "main-session",
        "cwd": str(root),
        "prompt": "Build report",
        **extras,
    }


def test_fast_preparation_protocol_and_delivery_after_output(tmp_path: Path) -> None:
    # StringIO stands in for host transport. The call log checks that guidance was
    # prepared with bounded inputs and its adapter return was recorded afterward.
    app = ApplicationDouble(tmp_path)
    output, error = io.StringIO(), io.StringIO()
    assert run_hook(app, io.StringIO(json.dumps(event(tmp_path))), output, error) == 0
    result = json.loads(output.getvalue())
    assert result["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "Do not remove leading zeros." in result["hookSpecificOutput"]["additionalContext"]
    assert ("prepare", {"kind": "brief_inputs", "paths": None, "reuse_returned": True}) in app.calls
    assert app.calls[-1][0:3] == ("delivery", "brief", "adapter_returned")
    assert error.getvalue() == ""


def test_stop_never_prepares_or_closes(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    assert handle_event(app, event(tmp_path, "Stop", stop_hook_active=True)) == {}
    assert not any(call[0] == "prepare" for call in app.calls)
    assert app.active is not None


def test_no_task_never_invents_baseline(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    app.active = None
    result = handle_event(app, event(tmp_path, "SessionStart", source="startup"))
    assert "no active task" in result["systemMessage"] and "hookSpecificOutput" not in result
    assert handle_event(app, event(tmp_path)) == {}
    assert handle_event(app, event(tmp_path, "SessionStart", source="compact")) == {}
    tool = event(tmp_path, "PostToolUse", tool_name="Edit", tool_input={}, tool_use_id="tool-1")
    assert handle_event(app, tool) == {}
    assert app.calls == []


def test_compaction_restores_generation_and_duplicate_tools_are_scoped(tmp_path: Path) -> None:
    # A repeated tool ID is ignored only within its generation. After compaction,
    # the same ID belongs to fresh context and may trigger guidance again.
    app = ApplicationDouble(tmp_path)
    tool = event(
        tmp_path,
        "PostToolUse",
        tool_name="Edit",
        tool_input={"file_path": str(tmp_path / "importer.py")},
        tool_use_id="tool-1",
    )
    first = handle_event(app, tool)
    assert first["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert handle_event(app, tool) == {}
    compact = handle_event(
        app, event(tmp_path, "SessionStart", source="compact", extra_host_field=True)
    )
    assert compact["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert app.generation == 1
    assert handle_event(app, tool) != {}
    assert (
        "prepare",
        {"kind": "brief_inputs", "paths": ["importer.py"], "reuse_returned": False},
    ) in app.calls


def test_identical_prompts_still_check_current_project_inputs(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    handle_event(app, event(tmp_path))
    handle_event(app, event(tmp_path))
    assert sum(call[0] == "prepare" for call in app.calls) == 2


def test_shell_activity_marks_review_pending_without_guessing_paths(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    result = handle_event(
        app,
        event(
            tmp_path,
            "PostToolUse",
            tool_name="Bash",
            tool_input={"command": "anything"},
            tool_use_id="shell",
        ),
    )
    assert "review is pending" in result["hookSpecificOutput"]["additionalContext"]
    assert not any(call[0] == "prepare" for call in app.calls)


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "LS", "NotebookRead"])
def test_known_reads_mark_pending_without_injecting_context(tmp_path: Path, tool: str) -> None:
    app = ApplicationDouble(tmp_path)
    result = handle_event(
        app,
        event(
            tmp_path,
            "PostToolUse",
            tool_name=tool,
            tool_input={"file_path": str(tmp_path / "importer.py")},
            tool_use_id="read-once",
        ),
    )
    assert result == {}
    assert ("pending", "PostToolUse", "read-once", None) in app.calls
    assert not any(call[0] in {"prepare", "delivery"} for call in app.calls)


def test_read_without_active_task_returns_no_reminder_or_mutation(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    app.active = None
    result = handle_event(
        app,
        event(
            tmp_path,
            "PostToolUse",
            tool_name="Read",
            tool_input={"file_path": str(tmp_path / "importer.py")},
            tool_use_id="read-no-task",
        ),
    )
    assert result == {}
    assert app.calls == []


def test_unknown_namespaced_tools_still_request_explicit_review(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    result = handle_event(
        app,
        event(
            tmp_path,
            "PostToolUse",
            tool_name="mcp__filesystem__read_file",
            tool_input={"path": str(tmp_path / "importer.py")},
            tool_use_id="unknown-tool",
        ),
    )
    assert "review is pending" in result["hookSpecificOutput"]["additionalContext"]
    assert not any(call[0] == "prepare" for call in app.calls)


def test_competing_session_is_degraded_not_rebound(tmp_path: Path) -> None:
    app = ApplicationDouble(tmp_path)
    app.session = "existing-session"
    output, error = io.StringIO(), io.StringIO()
    run_hook(app, io.StringIO(json.dumps(event(tmp_path))), output, error)
    assert "session_conflict" in output.getvalue()
    assert app.session == "existing-session"
    assert "session_conflict" in error.getvalue()
    assert not any(call[0] == "prepare" for call in app.calls)


@pytest.mark.parametrize(
    "extras",
    [
        {"hook_event_name": "FutureEvent"},
        {"agent_id": "subagent"},
        {"cwd": "/"},
        {"session_id": ""},
    ],
)
def test_unsupported_ingress_is_diagnostic_without_mutation(
    tmp_path: Path, extras: dict[str, Any]
) -> None:
    app = ApplicationDouble(tmp_path)
    with pytest.raises(HookInputError):
        handle_event(app, event(tmp_path, **extras))
    assert app.calls == []


def test_bounded_input_and_malformed_json() -> None:
    # Include one byte beyond the 1 MiB ingress limit and an unencodable surrogate.
    for raw in ("[]", "not-json", "x" * 1_048_577, "\ud800"):
        with pytest.raises(HookInputError):
            read_event(io.StringIO(raw))


@pytest.mark.parametrize(
    "extras",
    [
        {"hook_event_name": []},
        {"hook_event_name": {}},
        {"hook_event_name": None},
        {"hook_event_name": 1},
        {"hook_event_name": "FutureEvent"},
        {"session_id": ""},
        {"session_id": "s" * 4097},
        {"cwd": None},
        {"agent_id": "subagent"},
        {"prompt": None},
        {"hook_event_name": "SessionStart", "source": []},
        {"hook_event_name": "SessionStart", "source": {}},
        {"hook_event_name": "PostToolUse", "tool_input": {}},
        {"hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": {}},
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": [],
            "tool_use_id": "tool-1",
        },
    ],
)
def test_invalid_event_fields_are_rejected_before_application_setup(
    tmp_path: Path, extras: dict[str, Any]
) -> None:
    def unexpected_setup() -> ApplicationDouble:
        pytest.fail("Invalid event fields must be rejected before application setup.")

    output, error = io.StringIO(), io.StringIO()
    assert (
        run_hook(
            stdin=io.StringIO(json.dumps(event(tmp_path, **extras))),
            stdout=output,
            stderr=error,
            app_factory=unexpected_setup,
        )
        == 0
    )
    response = json.loads(output.getvalue())
    assert "degraded_hook" in response["systemMessage"]
    assert "hookSpecificOutput" not in response
    assert "degraded_hook" in error.getvalue()


def test_protected_overflow_returns_diagnostic_and_no_delivery(tmp_path: Path) -> None:
    class Overflow(ApplicationDouble):
        def prepare_task(self, **kwargs: Any) -> dict[str, Any]:
            raise BudgetTooSmall(9000, 8000, ["large-decision"])

    app = Overflow(tmp_path)
    output, error = io.StringIO(), io.StringIO()
    run_hook(app, io.StringIO(json.dumps(event(tmp_path))), output, error)
    assert "budget_too_small" in output.getvalue()
    assert "additionalContext" not in output.getvalue()
    assert not any(call[0] == "delivery" for call in app.calls)


def test_failed_stdout_is_not_recorded_as_delivery(tmp_path: Path) -> None:
    # Preparing text is not enough: a broken transport must leave delivery unconfirmed.
    class BrokenOutput(io.StringIO):
        def write(self, text: str) -> int:
            raise BrokenPipeError

    app = ApplicationDouble(tmp_path)
    with pytest.raises(BrokenPipeError):
        run_hook(app, io.StringIO(json.dumps(event(tmp_path))), BrokenOutput(), io.StringIO())
    assert not any(call[0] == "delivery" for call in app.calls)


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX hook timer required")
def test_application_factory_runs_inside_hook_deadline(tmp_path: Path) -> None:
    output, error = io.StringIO(), io.StringIO()

    def slow_setup() -> ApplicationDouble:
        time.sleep(1)
        pytest.fail("Application construction should have been interrupted")

    assert (
        run_hook(
            stdin=io.StringIO(json.dumps(event(tmp_path))),
            stdout=output,
            stderr=error,
            deadline_seconds=0.03,
            app_factory=slow_setup,
        )
        == 0
    )
    assert "degraded_hook" in json.loads(output.getvalue())["systemMessage"]
    assert "degraded_hook" in error.getvalue()


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX hook timer required")
@pytest.mark.parametrize("caught_error", [OSError, Exception])
def test_deadline_escapes_ordinary_recovery_handlers(
    tmp_path: Path, caught_error: type[Exception]
) -> None:
    # Cancellation must escape normal error recovery so slow work cannot consume
    # more time merely by catching an ordinary exception.
    recovered = False

    class RecoveringApplication(ApplicationDouble):
        def prepare_task(self, **kwargs: Any) -> dict[str, Any]:
            nonlocal recovered
            try:
                time.sleep(1)
            except caught_error:
                recovered = True
            return super().prepare_task(**kwargs)

    app = RecoveringApplication(tmp_path)
    output, error = io.StringIO(), io.StringIO()
    run_hook(app, io.StringIO(json.dumps(event(tmp_path))), output, error, deadline_seconds=0.03)
    assert not recovered
    assert "degraded_hook" in json.loads(output.getvalue())["systemMessage"]
    assert not any(call[0] == "delivery" for call in app.calls)


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX hook timer required")
def test_deadline_rolls_back_partial_storage_work_and_restores_alarm(tmp_path: Path) -> None:
    # Interrupt while a transaction and checkout lock are held. Both must unwind,
    # and the caller's signal state must be restored before returning diagnostics.
    db = Database(tmp_path / "private")
    previous_handler = signal.getsignal(signal.SIGALRM)

    def interrupted_setup() -> ApplicationDouble:
        with db.lock(), db.connect() as connection:
            connection.execute("INSERT INTO settings VALUES ('partial','{}')")
            time.sleep(1)
        pytest.fail("Deadline should roll back this transaction")

    output = io.StringIO()
    run_hook(
        stdin=io.StringIO(json.dumps(event(tmp_path))),
        stdout=output,
        stderr=io.StringIO(),
        deadline_seconds=0.03,
        app_factory=interrupted_setup,
    )
    assert "degraded_hook" in json.loads(output.getvalue())["systemMessage"]
    assert not db.rows("SELECT * FROM settings WHERE key='partial'")
    with db.lock(timeout=0.1):
        pass
    assert signal.getsignal(signal.SIGALRM) == previous_handler
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX hook timer required")
def test_delivery_wait_uses_remaining_deadline_without_second_response(tmp_path: Path) -> None:
    # Delivery bookkeeping occurs after output. A timeout there may warn on stderr,
    # but must not emit a second JSON response or falsely record a return event.
    output, error = io.StringIO(), io.StringIO()

    class BlockedDelivery(ApplicationDouble):
        def record_delivery(self, *args: Any) -> dict[str, Any]:
            assert json.loads(output.getvalue())["hookSpecificOutput"]
            time.sleep(1)
            return super().record_delivery(*args)

    app = BlockedDelivery(tmp_path)
    assert (
        run_hook(
            app, io.StringIO(json.dumps(event(tmp_path))), output, error, deadline_seconds=0.03
        )
        == 0
    )
    assert "hookSpecificOutput" in json.loads(output.getvalue())
    assert len(output.getvalue().splitlines()) == 1
    assert "delivery_unconfirmed" in error.getvalue()
    assert not any(call[0] == "delivery" for call in app.calls)


def test_delivery_storage_failure_does_not_rewrite_flushed_response(tmp_path: Path) -> None:
    class UnavailableDelivery(ApplicationDouble):
        def record_delivery(self, *args: Any) -> dict[str, Any]:
            raise StorageUnavailable("Storage became unavailable after response output")

    output, error = io.StringIO(), io.StringIO()
    run_hook(UnavailableDelivery(tmp_path), io.StringIO(json.dumps(event(tmp_path))), output, error)
    assert "hookSpecificOutput" in json.loads(output.getvalue())
    assert len(output.getvalue().splitlines()) == 1
    assert "delivery_unconfirmed" in error.getvalue()


def test_hook_bounds_checkout_and_sqlite_lock_waits_without_an_alarm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(signal, "setitimer", raising=False)
    db = Database(tmp_path / "state")
    with deadline(0.25), db.connect() as connection:
        assert 0 < connection.execute("PRAGMA busy_timeout").fetchone()[0] <= 250
    # An ordinary connection retains the application's normal wait afterwards.
    with db.connect() as connection:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 3000

    def contended_setup() -> ApplicationDouble:
        with db.lock():
            pytest.fail("the outer lock must remain held")

    output = io.StringIO()
    start = time.monotonic()
    with db.lock():
        status = run_hook(
            stdin=io.StringIO(json.dumps(event(tmp_path))),
            stdout=output,
            stderr=io.StringIO(),
            deadline_seconds=0.04,
            app_factory=contended_setup,
        )
    assert status == 0 and "degraded" in json.loads(output.getvalue())["systemMessage"]
    assert time.monotonic() - start < 1


def test_legacy_hook_preserves_unicode_on_a_non_utf8_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LocalizedApp(ApplicationDouble):
        def prepare_task(self, **kwargs: Any) -> dict[str, Any]:
            return {"brief_id": "brief", "text": "固有の識別子"}

    app = LocalizedApp(tmp_path)
    payload = event(tmp_path, session_id="équipe")
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    output = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="ascii"))
    sink = io.TextIOWrapper(output, encoding="ascii")
    assert run_hook(app, stdout=sink) == 0
    assert app.session == "équipe"
    assert (
        json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"] == "固有の識別子"
    )
