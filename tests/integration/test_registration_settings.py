"""Check checkout identity, local capture exclusions and diagnostic reporting."""

import json
import subprocess
from pathlib import Path

import pytest

from handoff.application import App
from handoff.domain.errors import ConfigError, InvalidDecisionSet, SaveConflict
from handoff.infrastructure.documents import parse_decision
from handoff.infrastructure.integration import install, uninstall
from handoff.infrastructure.snapshots import DEFAULT_EXCLUSIONS


def repository(path: Path) -> Path:
    """Create a real Git checkout for testing identity and local-storage registration."""
    path.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(path), "init", "--initial-branch=main"], check=True, capture_output=True
    )
    return path


@pytest.mark.parametrize("storage_location", ["checkout", "parent"])
def test_checkout_root_or_ancestor_state_refused_before_database_write(
    tmp_path: Path, storage_location: str
) -> None:
    root = repository(tmp_path / "checkout")
    state_dir = root if storage_location == "checkout" else tmp_path
    with pytest.raises(SaveConflict, match="checkout root or one of its parents"):
        App(root, state_dir=state_dir)
    assert not (root / "state.sqlite3").exists()
    assert not (tmp_path / "state.sqlite3").exists()
    assert not (state_dir / "state.lock").exists()


def test_explicit_state_directory_is_bound_to_one_checkout(tmp_path: Path) -> None:
    # Two App instances may share one checkout's storage, but different checkouts
    # must not share task history or local trust through the same state directory.
    first = repository(tmp_path / "first")
    second = repository(tmp_path / "second")
    state = tmp_path / "private-state"
    original = App(first, state_dir=state)
    assert App(first, state_dir=state).checkout.identity == original.checkout.identity
    with pytest.raises(SaveConflict, match="different checkout"):
        App(second, state_dir=state)
    saved = original.db.rows("SELECT payload FROM settings WHERE key='checkout_identity'")
    assert json.loads(saved[0]["payload"])["identity"] == original.checkout.identity


@pytest.mark.parametrize(
    "raw",
    [
        b"{broken",
        b"[]",
        b"null",
        b'{"exclude_patterns": "src/**"}',
        b'{"exclude_patterns": [], "unknown": 1}',
        b'{"exclude_patterns": ["src/**"]}' + b" " * 65536,
    ],
    ids=["invalid-json", "array", "null", "scalar-pattern", "unknown-field", "oversize"],
)
def test_malformed_or_oversized_capture_preferences_are_typed_errors(
    tmp_path: Path, raw: bytes
) -> None:
    app = App(repository(tmp_path / "checkout"), state_dir=tmp_path / "private-state")
    (app.state_dir / "capture-policy.json").write_bytes(raw)
    with pytest.raises(ConfigError):
        app.sync_index()
    doctor = app.doctor()
    assert doctor["configuration"]["valid"] is False
    assert doctor["configuration"]["error"]["code"] == "invalid_configuration"


def test_positive_local_exclusions_visible_in_doctor_and_capture(tmp_path: Path) -> None:
    app = App(repository(tmp_path / "checkout"), state_dir=tmp_path / "private-state")
    (app.root / "private-notes").mkdir()
    (app.root / "private-notes/note.txt").write_text("locally restricted text")
    (app.root / "visible.txt").write_text("ordinary project text")
    (app.state_dir / "capture-policy.json").write_text(
        json.dumps({"exclude_patterns": ["private-notes/**"]})
    )
    doctor = app.doctor()
    assert doctor["configuration"]["valid"] is True
    assert "private-notes/**" in doctor["capture_policy"]["exclude_patterns"]
    assert all(
        pattern in doctor["capture_policy"]["exclude_patterns"] for pattern in DEFAULT_EXCLUSIONS
    )
    task = app.start_task("Inspect declared inputs", [])
    paths = {entry["path"] for entry in app.snapshot(task["baseline_snapshot_id"])["files"]}
    assert "visible.txt" in paths
    assert "private-notes/note.txt" not in paths


@pytest.mark.parametrize("pattern", ["!.env", "!**/.env", "  !.env", "\t!.env"])
def test_local_negation_cannot_undo_sensitive_default_exclusions(
    tmp_path: Path, pattern: str
) -> None:
    # Local preferences may exclude more inputs, but cannot re-include default
    # exclusions through negated patterns or hidden leading whitespace.
    app = App(repository(tmp_path / "checkout"), state_dir=tmp_path / "private-state")
    (app.root / ".env").write_text("SENSITIVE_EXAMPLE=constructed-test-value\n")
    (app.state_dir / "capture-policy.json").write_text(json.dumps({"exclude_patterns": [pattern]}))
    with pytest.raises(ConfigError):
        app.start_task("Inspect inputs", [])
    assert not app.db.rows("SELECT task_id FROM tasks")


def test_doctor_integration_states_follow_settings_and_retained_uninstall_manifest(
    tmp_path: Path,
) -> None:
    app = App(repository(tmp_path / "checkout"), state_dir=tmp_path / "private-state")
    initial = app.doctor()["integration"]
    assert initial == {"installed": False, "configured": False}
    install(app.root, app.state_dir)
    installed = app.doctor()["integration"]
    assert installed == {"installed": True, "configured": True}
    settings_path = app.root / ".claude/settings.local.json"
    settings = json.loads(settings_path.read_text())
    first = settings["hooks"]["SessionStart"][0]["hooks"][0]
    original_command = first["command"]
    first["command"] = "user-modified command"
    settings_path.write_text(json.dumps(settings))
    changed = app.doctor()["integration"]
    assert changed["installed"] is True
    assert changed["configured"] is False
    first["command"] = original_command
    settings_path.write_text(json.dumps(settings))
    uninstall(app.root, app.state_dir)
    assert (app.state_dir / "integration-install.json").exists()
    removed = app.doctor()["integration"]
    assert removed == {"installed": False, "configured": False}


@pytest.mark.parametrize("raw", ["{invalid", "[]", "null", '{"owned": ["bad-entry"]}'])
def test_corrupt_integration_manifest_is_diagnostic_without_crashing(
    tmp_path: Path, raw: str
) -> None:
    app = App(repository(tmp_path / "checkout"), state_dir=tmp_path / "private-state")
    (app.state_dir / "integration-install.json").write_text(raw)
    status = app.doctor()["integration"]
    assert status["installed"] is False
    assert status["configured"] is False
    assert status["configuration_error"]


@pytest.mark.parametrize("pattern", [" !src/**", "\t!src/**"])
def test_whitespace_cannot_hide_negated_shared_scope(pattern: str) -> None:
    candidate = f"""---
schema_version: 1
id: positive-scopes
status: accepted
applies_to: ["**", {json.dumps(pattern)}]
checks: []
supersedes: []
---
## Decision
Keep the global protected requirement.
"""
    with pytest.raises(InvalidDecisionSet):
        parse_decision("docs/decisions/positive-scopes.md", candidate.encode())


def test_doctor_reports_native_settings_independently_of_host_approval(tmp_path: Path) -> None:
    from handoff.infrastructure.hook_definitions import SETTINGS_PATHS, Agent

    app = App(repository(tmp_path / "workspace"), state_dir=tmp_path / "state")
    assert not any(item["configured"] for item in app.doctor()["agents"].values())
    install(app.root, app.state_dir, agent=Agent.codex, guard=True)
    bad = app.root / SETTINGS_PATHS[Agent.gemini]
    bad.parent.mkdir()
    bad.write_text('{"hooks":{"SessionStart":42}}')
    statuses = app.doctor()["agents"]
    assert statuses["codex"] == {
        "configured": True,
        "guard": True,
        "settings_path": str(app.root / SETTINGS_PATHS[Agent.codex]),
    }
    assert not statuses["gemini"]["configured"] and statuses["gemini"]["configuration_error"]
    assert not statuses["claude"]["configured"]
    uninstall(app.root, app.state_dir, agent=Agent.codex)
    assert not app.doctor()["agents"]["codex"]["configured"]
