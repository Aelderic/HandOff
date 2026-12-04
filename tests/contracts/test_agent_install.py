"""Checkout-local installation, ownership, and public command contracts."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from handoff.cli import cli
from handoff.domain.errors import SaveConflict
from handoff.infrastructure import integration
from handoff.infrastructure.hook_definitions import SETTINGS_PATHS, Agent
from handoff.infrastructure.integration import install, uninstall

EVENTS = {
    Agent.claude: ("SessionStart", "PreToolUse"),
    Agent.codex: ("SessionStart", "PreToolUse", "PostCompact"),
    Agent.gemini: ("SessionStart", "AfterTool", "BeforeTool", "PreCompress"),
    Agent.copilot: ("sessionStart", "postToolUse", "preToolUse", "preCompact"),
}


@pytest.mark.parametrize("agent", Agent)
def test_settings_match_the_host_and_guard_can_be_disabled(tmp_path: Path, agent: Agent) -> None:
    root, state = tmp_path / "checkout with spaces", tmp_path / "private"
    root.mkdir()
    result = install(root, state, agent=agent, guard=True)
    path = root / SETTINGS_PATHS[agent]
    raw = path.read_bytes()
    assert str(tmp_path).encode() not in raw
    settings = json.loads(raw)
    assert set(result["added"]) == set(settings["hooks"]) == set(EVENTS[agent])
    for event, (entry,) in settings["hooks"].items():
        if event in {"PreCompress", "preCompact", "PostCompact"}:
            phase = "compact"
            assert "matcher" not in entry
        elif event.lower().endswith("start"):
            phase = "start"
        elif event in {"PreToolUse", "BeforeTool", "preToolUse"}:
            phase = "before"
        else:
            phase = "after"
        args = ["agent", "hook", agent.value, phase]
        if phase == "before":
            args.append("--guard")
        if agent is Agent.copilot:
            assert settings["version"] == 1
            assert entry["exec"] == "handoff" and entry["args"] == args
            assert entry["timeoutSec"] == 5 and entry["cwd"] == "."
            if phase in {"before", "after"}:
                assert entry["matcher"] == "edit|create"
        else:
            (command,) = entry["hooks"]
            assert command["command"] == " ".join(["handoff", *args])
            assert command["timeout"] == (5000 if agent is Agent.gemini else 5)
            if phase in {"before", "after"}:
                assert (
                    entry["matcher"]
                    == {
                        Agent.claude: "Edit|Write|NotebookEdit",
                        Agent.codex: "^apply_patch$",
                        Agent.gemini: "^(write_file|replace)$",
                    }[agent]
                )
    assert install(root, state, agent=agent, guard=True)["added"] == []
    assert path.read_bytes() == raw
    assert install(root, state, agent=agent)["installed"]
    assert "--guard" not in path.read_text()
    expected = set(EVENTS[agent]) - {"BeforeTool", "preToolUse"}
    assert set(json.loads(path.read_text())["hooks"]) == expected
    assert set(uninstall(root, state, agent=agent)["removed"]) == expected
    assert not path.exists()
    assert not uninstall(root, state, agent=agent)["removed"]


@pytest.mark.parametrize("agent", Agent)
def test_remove_only_owned_settings_and_retain_existing_empty_events(
    tmp_path: Path, agent: Agent
) -> None:
    root, state = tmp_path / "project", tmp_path / "state"
    path = root / SETTINGS_PATHS[agent]
    path.parent.mkdir(parents=True)
    start, *tools = EVENTS[agent]
    original = {"custom": "preserved", "hooks": {start: [], "unrelated": ["existing"]}}
    path.write_text(json.dumps(original))
    install(root, state, agent=agent)
    current = json.loads(path.read_text())
    current["hooks"][tools[0]][0]["custom"] = True
    path.write_text(json.dumps(current))
    reinstall = install(root, state, agent=agent)
    assert [item["event"] for item in reinstall["manual_review"]] == [tools[0]]
    removed = uninstall(root, state, agent=agent)
    assert [item["event"] for item in removed["manual_review"]] == [tools[0]]
    settings = json.loads(path.read_text())
    assert settings["custom"] == "preserved"
    assert settings["hooks"][start] == [] and settings["hooks"]["unrelated"] == ["existing"]
    assert settings["hooks"][tools[0]][0]["custom"]


def test_another_install_does_not_claim_shared_hooks(tmp_path: Path) -> None:
    root, state = tmp_path / "project", tmp_path / "original state"
    install(root, state, agent=Agent.gemini)
    path = root / SETTINGS_PATHS[Agent.gemini]
    # A project's own formatting also survives a no-op install.
    raw = json.dumps(json.loads(path.read_text()), separators=(",", ":")).encode()
    path.write_bytes(raw)
    other_state = tmp_path / "other state"
    assert install(root, other_state, agent=Agent.gemini)["added"] == []
    assert uninstall(root, other_state, agent=Agent.gemini)["removed"] == []
    assert path.read_bytes() == raw


def test_claude_modes_require_explicit_switch(tmp_path: Path) -> None:
    root, state = tmp_path / "project", tmp_path / "private"
    install(root, state)
    with pytest.raises(SaveConflict, match="handoff uninstall"):
        install(root, state, agent=Agent.claude)
    uninstall(root, state)
    install(root, state, agent=Agent.claude)
    with pytest.raises(SaveConflict, match="handoff agent uninstall claude"):
        install(root, state)
    uninstall(root, state, agent=Agent.claude)
    assert install(root, state)["installed"]


@pytest.mark.parametrize("interruption", ["before-settings", "after-settings"])
def test_install_recovers_interrupted_ownership_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    root, state = tmp_path / "project", tmp_path / "private"
    path = root / SETTINGS_PATHS[Agent.gemini]
    replace = integration._replace

    def interrupt(target: Path, raw: bytes | None, expected: bytes | None) -> None:
        if interruption == "before-settings" and target == path:
            raise KeyboardInterrupt()
        if interruption == "after-settings" and target != path and path.exists():
            raise KeyboardInterrupt()
        replace(target, raw, expected)

    monkeypatch.setattr(integration, "_replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        install(root, state, agent=Agent.gemini)
    monkeypatch.setattr(integration, "_replace", replace)
    assert install(root, state, agent=Agent.gemini)["installed"]
    assert len(uninstall(root, state, agent=Agent.gemini)["removed"]) == 3
    assert not path.exists()


@pytest.mark.parametrize("agent", Agent)
def test_independent_guard_is_not_changed_or_duplicated(tmp_path: Path, agent: Agent) -> None:
    root = tmp_path / "project"
    install(root, tmp_path / "owner", agent=agent, guard=True)
    path = root / SETTINGS_PATHS[agent]
    raw = path.read_bytes()
    with pytest.raises(SaveConflict, match="independently installed"):
        install(root, tmp_path / "another installer", agent=agent)
    assert path.read_bytes() == raw


def test_external_edit_during_install_can_be_merged_on_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, state = tmp_path / "project", tmp_path / "state"
    path = root / SETTINGS_PATHS[Agent.gemini]
    path.parent.mkdir(parents=True)
    path.write_text('{"theme":"first"}')
    replace = integration._replace

    def external_edit(target: Path, raw: bytes | None, expected: bytes | None) -> None:
        if target == path:
            path.write_text('{"theme":"second"}')
        replace(target, raw, expected)

    monkeypatch.setattr(integration, "_replace", external_edit)
    with pytest.raises(SaveConflict, match="changed"):
        install(root, state, agent=Agent.gemini)
    assert json.loads(path.read_text()) == {"theme": "second"}
    monkeypatch.setattr(integration, "_replace", replace)
    assert install(root, state, agent=Agent.gemini)["installed"]
    assert len(uninstall(root, state, agent=Agent.gemini)["removed"]) == 3
    assert json.loads(path.read_text()) == {"theme": "second"}


def test_cli_registers_workspace_and_dispatches_native_hooks_without_local_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, state = tmp_path / "project", tmp_path / "private"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    runner = CliRunner()
    args = ["--root", str(root), "--state-dir", str(state), "agent"]
    installed = runner.invoke(cli, [*args, "install", "gemini", "--guard"])
    assert installed.exit_code == 0, installed.output
    assert json.loads(installed.output)["installed"]
    removed = runner.invoke(cli, [*args, "uninstall", "gemini"])
    assert removed.exit_code == 0 and set(json.loads(removed.output)["removed"]) == set(
        EVENTS[Agent.gemini]
    )

    elsewhere = tmp_path / "host worktree with spaces"
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(elsewhere))
    monkeypatch.delenv("HANDOFF_STATE_DIR", raising=False)
    with patch("handoff.adapters.native_hooks.run_native_hook", return_value=0) as hook:
        result = runner.invoke(cli, ["agent", "hook", "claude", "start"])
        assert result.exit_code == 0, result.output
        hook.assert_called_once_with("claude", "start", elsewhere, guard=False, state_dir=None)
        result = runner.invoke(cli, [*args, "hook", "claude", "before", "--guard"])
        assert result.exit_code == 0, result.output
        hook.assert_called_with("claude", "before", root.resolve(), guard=True, state_dir=state)
    assert not elsewhere.exists()


def test_codex_keeps_independent_inline_toml_hooks_and_merges_missing_events(
    tmp_path: Path,
) -> None:
    root, state = tmp_path / "project", tmp_path / "state"
    inline = root / ".codex/config.toml"
    inline.parent.mkdir(parents=True)
    original = b"""# Team-maintained configuration.
[[hooks.SessionStart]]
[[hooks.SessionStart.hooks]]
type = "command"
command = "handoff agent hook codex start"
timeout = 5
"""
    inline.write_bytes(original)
    assert set(install(root, state, agent=Agent.codex)["added"]) == {"PreToolUse", "PostCompact"}
    path = root / SETTINGS_PATHS[Agent.codex]
    assert "SessionStart" not in json.loads(path.read_text())["hooks"]
    assert set(uninstall(root, state, agent=Agent.codex)["removed"]) == {
        "PreToolUse",
        "PostCompact",
    }
    assert not path.exists() and inline.read_bytes() == original
