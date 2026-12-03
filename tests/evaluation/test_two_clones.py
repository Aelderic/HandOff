"""Check the constructed Alice-and-Bob demonstration with real local Git clones.

The script shares a decision, exposes missing guidance, executes a failing/fixed
check and retains historical evidence. No live developer or coding agent is used.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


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
