"""Check hook installation/removal without overwriting unrelated or user-edited settings."""

import json
import os
import selectors
import shlex
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import handoff.infrastructure.integration as integration_module
from handoff.application import App
from handoff.domain.errors import SaveConflict, StorageUnavailable, UnsupportedInput
from handoff.infrastructure.integration import install, uninstall


def read(path: Path) -> dict:
    """Load saved settings so tests can compare ownership changes as structured data."""
    return json.loads(path.read_text())


def test_install_and_removal_preserve_unrelated_hooks(tmp_path: Path) -> None:
    root, state = tmp_path / "root", tmp_path / "state"
    (root / ".claude").mkdir(parents=True)
    path = root / ".claude/settings.local.json"
    original = {
        "permissions": {"allow": ["Read"]},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo existing"}]}]},
    }
    path.write_text(json.dumps(original))
    first = install(root, state)
    before = read(path)
    second = install(root, state)
    assert first["installed"] and second["installed"]
    assert read(path) == before
    assert len(before["hooks"]["Stop"]) == 2
    result = uninstall(root, state)
    assert len(result["removed"]) == 4
    assert read(path) == original
    assert (state / "integration-install.json").exists()
    assert uninstall(root, state)["removed"] == []


def test_user_modified_owned_entry_is_preserved_with_diff(tmp_path: Path) -> None:
    # Ownership is not permission to overwrite later user edits; report a diff instead.
    root, state = tmp_path / "root", tmp_path / "state"
    root.mkdir()
    install(root, state)
    path = root / ".claude/settings.local.json"
    settings = read(path)
    settings["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 17
    path.write_text(json.dumps(settings))
    reinstall = install(root, state)
    assert reinstall["manual_review"][0]["event"] == "Stop"
    assert "17" in reinstall["manual_review"][0]["diff"]
    result = uninstall(root, state)
    assert result["manual_review"][0]["event"] == "Stop"
    assert read(path)["hooks"]["Stop"][0]["hooks"][0]["timeout"] == 17


def test_malformed_and_linked_settings_are_never_overwritten(tmp_path: Path) -> None:
    root, state = tmp_path / "root", tmp_path / "state"
    (root / ".claude").mkdir(parents=True)
    path = root / ".claude/settings.local.json"
    path.write_text("{broken")
    with pytest.raises(SaveConflict):
        install(root, state)
    assert path.read_text() == "{broken"
    path.unlink()
    target = tmp_path / "external.json"
    target.write_text("{}")
    path.symlink_to(target)
    with pytest.raises(UnsupportedInput):
        install(root, state)
    assert target.read_text() == "{}"


def test_absolute_quoted_interpreter_command(tmp_path: Path) -> None:
    root, state = tmp_path / "project with spaces", tmp_path / "state"
    root.mkdir()
    install(root, state)
    settings = read(root / ".claude/settings.local.json")
    command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert shlex.split(command) == [
        sys.executable,
        "-E",
        "-P",
        "-m",
        "handoff",
        "--root",
        str(root.resolve()),
        "--state-dir",
        str(state.resolve()),
        "hook",
    ]


def test_installed_hook_uses_its_registered_custom_state(tmp_path: Path) -> None:
    root, state = tmp_path / "project", tmp_path / "custom state"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    (root / "README.md").write_text("Example project\n")
    app = App(root, state_dir=state)
    task = app.start_task("Keep this task in its custom storage", ["README.md"])
    install(root, state)
    command = read(root / ".claude/settings.local.json")["hooks"]["UserPromptSubmit"][0]["hooks"][
        0
    ]["command"]
    # If the installed command ever drops --state-dir, this decoy catches the
    # regression without creating or reading the user's real default history.
    decoy = tmp_path / "must-not-be-used"
    environment = {
        key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    environment["HANDOFF_STATE_DIR"] = str(decoy)
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "custom-session",
        "cwd": str(root),
        "prompt": "Continue",
    }
    completed = subprocess.run(
        shlex.split(command),
        input=json.dumps(event),
        text=True,
        capture_output=True,
        check=True,
        cwd=root,
        env=environment,
        timeout=15,
    )
    response = json.loads(completed.stdout)
    assert (
        "Keep this task in its custom storage"
        in response["hookSpecificOutput"]["additionalContext"]
    )
    assert app.briefs(task["task_id"])[-1]["delivery_state"] == "adapter_returned"
    assert not decoy.exists()


@pytest.mark.parametrize("operation", [install, uninstall], ids=["install", "uninstall"])
def test_process_lock_timeout_preserves_settings_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: Callable[[Path, Path], dict[str, Any]],
) -> None:
    root, state = tmp_path / "root", tmp_path / "state"
    root.mkdir()
    install(root, state)
    paths = (root / ".claude/settings.local.json", state / "integration-install.json")
    before = {path: path.read_bytes() for path in paths}
    # Exercise the public mutation with a short private budget, rather than
    # spending five seconds on each contention case in the contract suite.
    original_locked = integration_module._locked
    monkeypatch.setattr(
        integration_module, "_locked", lambda directory: original_locked(directory, timeout=0.05)
    )
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys\n"
            "with open(sys.argv[1], 'a+b') as handle:\n"
            " fcntl.flock(handle, fcntl.LOCK_EX)\n"
            " print('locked', flush=True)\n"
            " sys.stdin.read()\n",
            str(state / "integration.lock"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # A future deadline keeps this regression test bounded even if LOCK_EX is
    # accidentally made blocking again; releasing the holder frees that worker.
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            assert holder.stdout is not None
            with selectors.DefaultSelector() as ready:
                ready.register(holder.stdout, selectors.EVENT_READ)
                assert ready.select(timeout=5), "Lock holder did not become ready."
            assert holder.stdout.readline().strip() == "locked"
            attempt = executor.submit(operation, root, state)
            with pytest.raises(StorageUnavailable, match="integration lock"):
                attempt.result(timeout=2)
            assert {path: path.read_bytes() for path in paths} == before
        finally:
            try:
                holder.communicate(input="", timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.communicate(timeout=5)
    assert holder.returncode == 0
    assert operation(root, state)["manual_review"] == []


def test_integration_lock_is_released_when_settings_validation_fails(tmp_path: Path) -> None:
    root, state = tmp_path / "root", tmp_path / "state"
    (root / ".claude").mkdir(parents=True)
    settings = root / ".claude/settings.local.json"
    settings.write_text("{broken")
    with pytest.raises(SaveConflict):
        install(root, state)
    settings.write_text("{}")
    assert install(root, state)["installed"] is True
