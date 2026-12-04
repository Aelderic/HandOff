"""Portable provider configuration must honor the installer's private capture policy."""

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from handoff.application import context
from handoff.application.agent_setup import configure_agent
from handoff.cli import cli
from handoff.infrastructure.agent_state import get_agent_state
from handoff.infrastructure.git import register
from handoff.infrastructure.hook_definitions import SETTINGS_PATHS, Agent

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/customer-project"
SOURCE = "docs/decisions/customer-identifiers.md"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(context, "user_data_path", lambda *args, **kwargs: tmp_path / "data")
    monkeypatch.delenv("HANDOFF_STATE_DIR", raising=False)
    root = tmp_path / "project"
    shutil.copytree(EXAMPLE, root)
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    return root


def test_installed_command_applies_private_exclusions_without_inheriting_state(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "private state"
    state.mkdir()
    policy = state / "capture-policy.json"
    policy.write_text(json.dumps({"exclude_patterns": [SOURCE]}))
    runner = CliRunner()
    monkeypatch.chdir(project)
    # An installer process releases its checkout lease before the agent starts.
    # Windows keeps its storage directory in place for the life of that lease.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "handoff",
            "--state-dir",
            str(state),
            "agent",
            "install",
            "gemini",
        ],
        cwd=project,
        check=True,
        capture_output=True,
    )
    path = project / SETTINGS_PATHS[Agent.gemini]
    assert str(tmp_path) not in path.read_text()
    callback = json.loads(path.read_text())["hooks"]["AfterTool"][0]["hooks"][0]["command"]
    executable, *args = shlex.split(callback)
    assert executable == "handoff"
    payload = json.dumps(
        {
            "hook_event_name": "AfterTool",
            "tool_name": "replace",
            "cwd": str(project),
            "tool_input": {"file_path": "customer_app/importer.py"},
            "tool_response": {},
        }
    )
    hidden = runner.invoke(cli, args, input=payload)
    assert hidden.exit_code == 0 and json.loads(hidden.output) == {}
    policy.write_text('{"exclude_patterns":[]}')
    visible = runner.invoke(cli, args, input=payload)
    assert visible.exit_code == 0 and "Keep customer identifiers as strings" in visible.output
    state.rename(tmp_path / "temporarily unavailable")
    missing = runner.invoke(cli, args, input=payload)
    assert missing.exit_code == 0 and json.loads(missing.output) == {}
    (tmp_path / "temporarily unavailable").rename(state)
    removed = runner.invoke(cli, ["agent", "uninstall", "gemini"])
    assert removed.exit_code == 0 and not path.exists()
    assert get_agent_state(register(project), "gemini") is None


def test_local_pointer_is_isolated_by_provider_and_linked_worktree(
    project: Path,
    tmp_path: Path,
) -> None:
    checkout = register(project)
    checkout.git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "Initial",
    )
    sibling = tmp_path / "second worktree"
    checkout.git("worktree", "add", "--detach", str(sibling))
    owner_state, sibling_state = tmp_path / "owner", tmp_path / "sibling"
    configure_agent(project, Agent.copilot, state_dir=owner_state)
    linked = register(sibling)
    assert get_agent_state(checkout, "copilot") == owner_state
    assert get_agent_state(checkout, "claude") is None
    assert get_agent_state(linked, "copilot") is None
    configure_agent(sibling, Agent.copilot, state_dir=sibling_state)
    assert get_agent_state(linked, "copilot") == sibling_state
    configure_agent(project, Agent.copilot, state_dir=None, remove=True)
    assert get_agent_state(checkout, "copilot") is None
    assert get_agent_state(linked, "copilot") == sibling_state


def test_codex_linked_worktree_reuses_main_hooks_and_keeps_its_own_policy(
    project: Path,
    tmp_path: Path,
) -> None:
    from handoff.application.agent_guidance import lookup_guidance
    from handoff.domain.errors import SaveConflict
    from handoff.infrastructure.integration import agent_configuration

    main = register(project)
    main.git("add", "--", SOURCE, ".handoff/config.toml")
    main.git(
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture"
    )
    sibling = tmp_path / "second worktree"
    main.git("worktree", "add", "--detach", str(sibling))
    source = sibling / SOURCE
    source.write_text(
        source.read_text().replace(
            "Keep customer identifiers", "Linked checkout keeps customer identifiers"
        )
    )
    sibling_state = tmp_path / "sibling state"
    with pytest.raises(SaveConflict, match="main checkout"):
        configure_agent(sibling, Agent.codex, state_dir=sibling_state)
    assert not (sibling / ".codex").exists() and not (project / ".codex").exists()
    configure_agent(project, Agent.codex, state_dir=tmp_path / "main state")
    settings = project / SETTINGS_PATHS[Agent.codex]
    before = settings.read_bytes()
    result = configure_agent(sibling, Agent.codex, state_dir=sibling_state)
    assert result["added"] == [] and result["settings_path"] == str(settings)
    linked = register(sibling)
    assert get_agent_state(linked, "codex") == sibling_state
    assert agent_configuration(linked, Agent.codex)["settings_path"] == str(settings)
    assert "Linked checkout keeps" in lookup_guidance(sibling, SOURCE, provider="codex").context
    with pytest.raises(SaveConflict, match="--guard"):
        configure_agent(sibling, Agent.codex, state_dir=None, guard=True)
    assert configure_agent(sibling, Agent.codex, state_dir=None, remove=True)["removed"] == []
    assert not (sibling / ".codex").exists() and settings.read_bytes() == before
    assert get_agent_state(linked, "codex") == sibling_state
    configure_agent(project, Agent.codex, state_dir=None, remove=True)
    configure_agent(sibling, Agent.codex, state_dir=None, remove=True)
    assert get_agent_state(linked, "codex") is None
