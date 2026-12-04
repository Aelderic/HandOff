"""Check the constructed Alice-and-Bob demonstration with real local Git clones.

The script shares a decision, exposes missing guidance, executes a failing/fixed
check and retains historical evidence. No live developer or coding agent is used.
"""

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from handoff.adapters import guidance_cache
from handoff.adapters.native_hooks import run_native_hook
from handoff.application import App


def demo_module() -> ModuleType:
    """Load the demonstration script so tests can call its functions directly."""
    demo_path = Path(__file__).resolve().parents[2] / "scripts/demo.py"
    spec = importlib.util.spec_from_file_location("handoff_reference_demo", demo_path)
    assert spec is not None and spec.loader is not None
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    return demo


def test_two_clone_reference_journey(tmp_path: Path) -> None:
    # Run the scripted Git scenario end to end. These are constructed observations,
    # not evidence from live developers or coding agents.
    result = demo_module().run_journey(tmp_path / "journey")
    assert result["missing_initial_guidance"][0]["decision_id"] == "customer-identifiers"
    assert result["violating_run"]["verdict"] == "failed"
    assert result["corrected_run"]["verdict"] == "passed"
    assert result["corrected_run"]["freshness_after_later_edit"] == "historical"
    assert result["closed_state"] == "closed"


def test_demo_ignores_personal_signing_and_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Deliberately supply failing personal Git settings; demo setup must isolate them.
    hooks = tmp_path / "personal-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 97\n")
    hook.chmod(0o700)
    config = tmp_path / "personal-gitconfig"
    config.write_text(
        "[commit]\n    gpgsign = true\n"
        "[gpg]\n    program = /nonexistent-handoff-signing-program\n"
        f'[core]\n    hooksPath = "{hooks.as_posix()}"\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    alice, bob = demo_module().prepare_two_clones(tmp_path / "journey")
    decision = "docs/decisions/customer-identifiers.md"
    assert (alice / decision).read_bytes() == (bob / decision).read_bytes()


def test_codex_and_claude_receive_reviewed_decisions_across_two_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = demo_module()
    alice, bob = demo.prepare_two_clones(tmp_path / "journey")
    monkeypatch.setattr(guidance_cache, "user_cache_path", lambda *a, **kw: tmp_path / "cache")
    author = App(alice, state_dir=tmp_path / "alice-state")
    rule = "Use ISO 8601 dates in exported reports."
    draft = author.create_proposal(
        "---\nschema_version: 1\nid: report-dates\nstatus: proposed\n"
        f'applies_to: ["customer_app/reports.py"]\n---\n# Report dates\n\n## Decision\n\n{rule}\n'
    )
    record = "docs/decisions/report-dates.md"
    target = alice / record
    assert not target.exists()
    author.publish_proposal(draft["proposal_id"])
    demo.commit(alice, "Propose a shared report date format")
    demo.git(alice, "push", "origin", "main")
    demo.git(bob, "pull", "--ff-only")

    def before_edit(provider: str, checkout: Path) -> dict[str, Any]:
        event: dict[str, Any] = {
            "hook_event_name": "PreToolUse",
            "cwd": str(checkout),
            "session_id": f"{provider}-session",
        }
        if provider == "codex":
            event.update(
                turn_id="turn-1",
                tool_use_id="edit-1",
                tool_name="apply_patch",
                tool_input={
                    "command": "*** Begin Patch\n*** Update File: customer_app/reports.py\n"
                    "@@\n from collections.abc import Iterable, Mapping\n+# Report output\n*** End Patch"
                },
            )
        else:
            event.update(
                transcript_path=str(tmp_path / "claude-session.jsonl"),
                tool_name="Edit",
                tool_input={
                    "file_path": str(checkout / "customer_app/reports.py"),
                    "old_string": "def imported_count(",
                    "new_string": "def report_count(",
                },
            )
        output = io.StringIO()
        run_native_hook(
            provider,
            "before",
            checkout,
            state_dir=tmp_path / f"{checkout.name}-state",
            stdin=io.StringIO(json.dumps(event)),
            stdout=output,
        )
        return json.loads(output.getvalue())

    assert before_edit("codex", bob) == {}
    target.write_text(target.read_text().replace("status: proposed", "status: accepted"))
    demo.commit(alice, "Accept the reviewed report date format")
    demo.git(alice, "push", "origin", "main")
    assert before_edit("codex", bob) == {}  # Bob still has the proposed version.
    demo.git(bob, "pull", "--ff-only")
    message = before_edit("codex", bob)["hookSpecificOutput"]["additionalContext"]
    assert rule in message and record in message

    # The other developer can review and share an updated Markdown record the same way.
    revised = "Use UTC timestamps in exported reports."
    bob_record = bob / record
    bob_record.write_text(bob_record.read_text().replace(rule, revised))
    demo.commit(bob, "Record the reviewed UTC timestamp requirement")
    demo.git(bob, "push", "origin", "main")
    assert rule in before_edit("claude", alice)["hookSpecificOutput"]["additionalContext"]
    demo.git(alice, "pull", "--ff-only")
    message = before_edit("claude", alice)["hookSpecificOutput"]["additionalContext"]
    assert revised in message and rule not in message and record in message
    assert not (tmp_path / "bob-state").exists()
