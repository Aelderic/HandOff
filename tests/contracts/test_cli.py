"""Check CLI output, exact exports, retries and error handling in child processes."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from handoff.application import App
from handoff.infrastructure.locking import try_lock

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/customer-project"


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path]:
    """Copy the customer example into a fresh repository with separate private storage."""
    root = tmp_path / "checkout"
    shutil.copytree(EXAMPLE, root)
    subprocess.run(
        ["git", "-C", str(root), "init", "--initial-branch=main"], check=True, capture_output=True
    )
    return root, tmp_path / "private-state"


def command(root: Path, state: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI in a child process against explicit test-only checkout and storage paths."""
    env = {key: value for key, value in os.environ.items() if key != "HANDOFF_STATE_DIR"}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "handoff",
            "--root",
            str(root),
            "--state-dir",
            str(state),
            *arguments,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )


def test_help_and_version_work_outside_git_without_gui_import(tmp_path: Path) -> None:
    for argument in ("--help", "-h", "--version"):
        result = subprocess.run(
            [sys.executable, "-m", "handoff", argument],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert "HandOff" in result.stdout or "handoff" in result.stdout
    lazy = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys;import handoff.cli;assert 'fastapi' not in sys.modules;assert 'uvicorn' not in sys.modules",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert lazy.returncode == 0, lazy.stderr


def test_preview_is_read_only_and_init_is_repeatable(checkout: tuple[Path, Path]) -> None:
    root, state = checkout
    config = root / ".handoff/config.toml"
    original = config.read_bytes()
    preview = command(root, state, "init", "--preview")
    assert preview.returncode == 0, preview.stderr
    assert json.loads(preview.stdout)["config"] == "preserve existing"
    assert not state.exists()
    first = command(root, state, "init")
    second = command(root, state, "init")
    assert first.returncode == second.returncode == 0
    assert config.read_bytes() == original
    assert json.loads(second.stdout)["effective"] == 1


def test_agent_preview_measures_native_context_without_writing_state(
    checkout: tuple[Path, Path],
) -> None:
    from typer.testing import CliRunner

    from handoff.cli import cli

    root, state = checkout
    source = root / "docs/decisions/customer-identifiers.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace("Keep customer", "Conserver les clés"),
        encoding="utf-8",
        newline="\r\n",
    )
    runner = CliRunner()
    options = ["--root", str(root), "--state-dir", str(state)]
    preview = [*options, "agent", "preview", "--provider", "gemini"]
    target = "customer_app/importer.py"

    startup = runner.invoke(cli, preview)
    assert startup.exit_code == 0, startup.output
    assert json.loads(startup.output) == {
        "context_utf8_bytes": 0,
        "budget_utf8_bytes": 2048,
        "decisions": [],
    }
    scoped = [*preview, "--path", "README.md", "--path", f".{os.sep}{Path(target)}"]
    report = json.loads(runner.invoke(cli, scoped).output)
    raw = runner.invoke(cli, [*scoped, "--show-context"])
    assert raw.exit_code == 0, raw.output
    assert report["context_utf8_bytes"] == len(raw.stdout_bytes)
    (decision,) = report["decisions"]
    assert decision["id"] == "customer-identifiers" and decision["delivery"] == "full"
    assert 0 < decision["full_block_utf8_bytes"] < report["context_utf8_bytes"]
    assert not state.exists()

    event = {
        "hook_event_name": "AfterTool",
        "cwd": str(root),
        "tool_name": "replace",
        "tool_input": {"file_path": target},
        "tool_response": {},
    }
    hook = runner.invoke(
        cli, [*options, "agent", "hook", "gemini", "after"], input=json.dumps(event)
    )
    hook_context = json.loads(hook.output)["hookSpecificOutput"]["additionalContext"]
    assert raw.stdout_bytes == hook_context.encode("utf-8")
    assert "Conserver les clés" in hook_context

    config = root / ".handoff/config.toml"
    original = config.read_text(encoding="utf-8")
    for budget, expected in ((96, "reference"), (1, "omitted")):
        config.write_text(original.replace("[brief]", f"[brief]\nmax_hook_utf8_bytes = {budget}"))
        report = json.loads(runner.invoke(cli, scoped).output)
        assert report["context_utf8_bytes"] <= report["budget_utf8_bytes"] == budget
        assert report["decisions"][0] == {**decision, "delivery": expected}


def test_terminal_workflow_keeps_full_records_available(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from handoff.cli import cli

    root, state = checkout
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def terminal(*args: str) -> str:
        cli(args=["--root", str(root), "--state-dir", str(state), *args], standalone_mode=False)
        return capsys.readouterr().out

    setup = terminal("init")
    assert "Workspace ready" in setup and "handoff agent install" in setup and "codex" in setup
    assert "/hooks" in terminal("agent", "install", "codex")
    assert "/hooks" in json.loads(terminal("--json", "agent", "install", "codex"))["next_step"]
    assert "Removed" in terminal("agent", "uninstall", "codex")
    assert "Start a new agent session" in terminal("agent", "install", "gemini")
    assert json.loads(terminal("--json", "agent", "install", "gemini"))["installed"]
    assert "Removed" in terminal("agent", "uninstall", "gemini")
    decision_path = "docs/decisions/customer-identifiers.md"
    preview = terminal("agent", "preview", "--path", "customer_app/importer.py")
    assert "of 2,048 UTF-8 bytes" in preview and "customer-identifiers  [full]" in preview
    assert decision_path in preview
    assert decision_path in terminal("decision", "list")
    started = terminal(
        "task", "start", "Edit customer import", "--path", "customer_app/importer.py"
    )
    assert "Active task · Edit customer import" in started
    assert "handoff prepare" in started

    task = json.loads(terminal("--json", "task", "show"))
    assert task["task_id"] in started
    assert task == json.loads(command(root, state, "task", "show").stdout)

    importer = root / "customer_app/importer.py"
    importer.write_text(importer.read_text() + "\n# Import change\n")
    review = terminal("review")
    assert "Changed files (1)" in review
    assert "customer-identifiers · customer_app/importer.py" in review
    assert "preserve-leading-zeros" in review
    terminal("check", "trust", "preserve-leading-zeros")
    result = terminal("check", "run", "preserve-leading-zeros")
    assert "preserve-leading-zeros · passed · matches recorded inputs" in result
    assert "Check runs" in terminal("review")
    assert "Closed task · Edit customer import" in terminal("task", "close")


def test_cli_errors_are_bounded_json_on_stderr(checkout: tuple[Path, Path]) -> None:
    root, state = checkout
    bad_path = command(root, state, "agent", "preview", "--path", "../bad")
    assert bad_path.returncode == 1 and not bad_path.stdout
    assert json.loads(bad_path.stderr)["error"]["code"] == "unsupported_input"
    missing = command(root, state, "prepare")
    assert missing.returncode == 1
    assert not missing.stdout
    assert json.loads(missing.stderr)["error"]["code"] == "not_found"
    assert "Traceback" not in missing.stderr
    (root / "docs/decisions/customer-identifiers.md").write_text("invalid current decision")
    invalid = command(root, state, "decision", "validate")
    assert invalid.returncode == 1
    assert json.loads(invalid.stderr)["error"]["code"] == "invalid_decision_set"
    assert "Traceback" not in invalid.stderr


@pytest.mark.parametrize(
    ("arguments", "detail"),
    [
        (("hook", "--unknown-option"), "No such option"),
        (("hook", "unexpected-argument"), "Got unexpected extra argument"),
        (("--unknown-option", "hook"), "No such option"),
        (("--root",), "requires an argument"),
        (("--state-dir",), "requires an argument"),
        (("task", "start"), "Missing argument"),
    ],
)
def test_cli_usage_errors_keep_diagnostics_without_blocking_exit_code(
    checkout: tuple[Path, Path], arguments: tuple[str, ...], detail: str
) -> None:
    root, state = checkout
    result = command(root, state, *arguments)
    assert result.returncode == 1, result.stderr
    assert not result.stdout
    assert "Error" in result.stderr
    assert detail in result.stderr
    assert "Traceback" not in result.stderr
    assert not state.exists()


@pytest.mark.parametrize("arguments", [("hook",), ("task", "start", "Check privacy")])
def test_unexpected_errors_keep_tracebacks_without_dumping_private_locals(
    checkout: tuple[Path, Path], arguments: tuple[str, ...]
) -> None:
    root, state = checkout
    sentinel = "private-prompt-4b9bc316-must-not-appear-in-traceback"
    # An uncaught subprocess exception reaches Typer's real sys.excepthook;
    # CliRunner would catch it before the terminal traceback is rendered.
    script = """
import json
import sys

from handoff.adapters import claude_code
from handoff.application import App
from handoff.cli import main

def unexpected_hook_failure(app, event, delivery_receipts=None):
    private_prompt = event["prompt"]
    raise RuntimeError("Deliberate unexpected CLI failure")

def unexpected_task_failure(self, *args, **kwargs):
    private_prompt = json.load(sys.stdin)["prompt"]
    raise RuntimeError("Deliberate unexpected CLI failure")

claude_code.handle_event = unexpected_hook_failure
App.start_task = unexpected_task_failure
main()
"""
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"HANDOFF_STATE_DIR", "PYTHONPATH", "PYTHONHOME", "_TYPER_STANDARD_TRACEBACK"}
    }
    environment.update({"NO_COLOR": "1", "COLUMNS": "240", "TERM": "dumb"})
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "--root",
            str(root),
            "--state-dir",
            str(state),
            *arguments,
        ],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "private-traceback",
                "cwd": str(root),
                "prompt": sentinel,
            }
        ),
        capture_output=True,
        text=True,
        env=environment,
        timeout=20,
    )
    assert result.returncode == 1
    assert not result.stdout
    assert "Traceback" in result.stderr
    assert "RuntimeError: Deliberate unexpected CLI failure" in result.stderr
    assert "unexpected_hook_failure" in result.stderr or "unexpected_task_failure" in result.stderr
    assert sentinel not in result.stderr
    assert "private_prompt" not in result.stderr


def test_cli_start_retry_and_exact_export_keep_receipt_separate(
    checkout: tuple[Path, Path], tmp_path: Path
) -> None:
    # The request ID makes task creation repeatable. Export only instruction bytes;
    # the receipt and delivery event remain in local history.
    root, state = checkout
    args = (
        "task",
        "start",
        "Edit importer",
        "--path",
        "customer_app/importer.py",
        "--request-id",
        "cli-start-once",
    )
    first = command(root, state, *args)
    second = command(root, state, *args)
    assert first.returncode == second.returncode == 0
    assert json.loads(first.stdout)["task_id"] == json.loads(second.stdout)["task_id"]
    export = tmp_path / "exact-brief.md"
    prepared = command(root, state, "prepare", "--receipt", "--export", str(export))
    assert prepared.returncode == 0, prepared.stderr
    brief = json.loads(prepared.stdout)
    assert export.read_bytes() == brief["text"].encode()
    retained = App(root, state_dir=state).briefs()[0]
    assert retained["receipt"] == brief["receipt"]
    assert retained["delivery_state"] == "exported"
    existing = command(root, state, "prepare", "--export", str(export))
    assert existing.returncode == 1
    assert json.loads(existing.stderr)["error"]["code"] == "save_conflict"
    assert export.read_bytes() == brief["text"].encode()


def test_cli_untrusted_run_does_not_execute_and_trusted_retry_reuses_result(
    checkout: tuple[Path, Path],
) -> None:
    # The shared check name grants no execution permission. After local approval,
    # retry the same request and require the original run rather than a second test.
    root, state = checkout
    assert command(root, state, "task", "start", "Check importer").returncode == 0
    untrusted = command(root, state, "check", "run", "preserve-leading-zeros")
    assert untrusted.returncode == 1
    assert json.loads(untrusted.stderr)["error"]["code"] == "untrusted_check"
    assert not App(root, state_dir=state).db.rows("SELECT run_id FROM check_runs")
    assert command(root, state, "check", "trust", "preserve-leading-zeros").returncode == 0
    args = ("check", "run", "preserve-leading-zeros", "--request-id", "cli-check-once")
    one = command(root, state, *args)
    two = command(root, state, *args)
    assert one.returncode == two.returncode == 0, (one.stderr, two.stderr)
    first, second = json.loads(one.stdout), json.loads(two.stdout)
    assert first["run_id"] == second["run_id"]
    assert first["verdict"] == second["verdict"] == "passed"
    assert second["freshness"] == "matches_recorded_inputs"
    assert len(App(root, state_dir=state).db.rows("SELECT run_id FROM check_runs")) == 1


@pytest.mark.parametrize("fresh_state", [True, False])
def test_installed_hook_deadline_covers_application_construction_lock(
    checkout: tuple[Path, Path], fresh_state: bool
) -> None:
    root, state = checkout
    if not fresh_state:
        App(root, state_dir=state)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    database_exists = (state / "state.sqlite3").exists()
    assert database_exists is not fresh_state
    executable = Path(sys.executable).with_name("handoff.exe" if os.name == "nt" else "handoff")
    assert executable.is_file(), "The installed console entry point must be tested"
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"HANDOFF_STATE_DIR", "PYTHONPATH", "PYTHONHOME"}
    }
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "locked-construction",
        "cwd": str(root),
        "prompt": "Continue the recorded task.",
    }
    with (state / "state.lock").open("a+b") as lock:
        # Hold the actual cross-process lock through response collection. A hook
        # cannot pass this test by waiting for construction's normal five-second wait.
        try_lock(lock.fileno())
        started = time.monotonic()
        process = subprocess.Popen(
            [str(executable), "--root", str(root), "--state-dir", str(state), "hook"],
            cwd=root.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
        )
        try:
            stdout, stderr = process.communicate(json.dumps(event), timeout=4.9)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
        elapsed = time.monotonic() - started
        assert elapsed < 5, "The hook must leave margin under the installed host timeout"
        assert process.returncode == 0, stderr
        response = json.loads(stdout)
        assert "systemMessage" in response
        assert "degraded" in response["systemMessage"].lower()
        assert "HandOff:" in stderr
        assert "Traceback" not in stderr
        assert (state / "state.sqlite3").exists() == database_exists


def test_decision_show_returns_only_current_visible_wording(checkout: tuple[Path, Path]) -> None:
    root, state = checkout
    show_args = ["decision", "show", "customer-identifiers", "--provider", "gemini"]
    source = root / "docs/decisions/customer-identifiers.md"
    header = source.read_bytes().partition(b"## Decision")[0]
    wording = "\r\nKeep café IDs as strings.  \r\n\r\n".encode()
    source.write_bytes(header + b"## Decision\r\n" + wording + b"## Rationale\r\nOther material.")

    def show(*options: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "handoff", *options, *show_args],
            cwd=root / "customer_app",
            capture_output=True,
            env={key: value for key, value in os.environ.items() if key != "HANDOFF_STATE_DIR"},
            timeout=20,
        )

    read = show("--state-dir", str(state))
    assert read.returncode == 0, read.stderr
    assert read.stdout == wording
    assert not state.exists()
    assert command(root, state, "agent", "install", "gemini").returncode == 0
    policy = state / "capture-policy.json"
    policy.write_text(json.dumps({"exclude_patterns": [source.relative_to(root).as_posix()]}))
    hidden = show()
    assert hidden.returncode == 1 and not hidden.stdout
    assert json.loads(hidden.stderr)["error"]["code"] == "not_found"
    policy.unlink()
    source.write_bytes(source.read_bytes().replace(b"status: accepted", b"status: proposed"))
    draft = show()
    assert draft.returncode == 1 and not draft.stdout
    assert json.loads(draft.stderr)["error"]["code"] == "not_found"
