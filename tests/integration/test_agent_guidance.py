"""Native agents read the same accepted rule versions without creating a task."""

import shutil
import subprocess
from pathlib import Path

import pytest

from handoff.application.agent_guidance import Guidance, lookup_guidance

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/customer-project"
SOURCE = "docs/decisions/customer-identifiers.md"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    shutil.copytree(EXAMPLE, root)
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    return root


def test_rule_is_advisory_for_code_and_reviewable_at_its_source(checkout: Path) -> None:
    state_dir = checkout.parent / "private"
    assert lookup_guidance(checkout, None, state_dir=state_dir) == Guidance()
    assert lookup_guidance(checkout, "notes.txt", state_dir=state_dir) == Guidance()
    matched = lookup_guidance(checkout, "customer_app/importer.py", state_dir=state_dir)
    assert "Keep customer identifiers as strings" in matched.context and not matched.question
    assert lookup_guidance(checkout / "customer_app", "importer.py", state_dir=state_dir) == matched
    source = lookup_guidance(checkout, SOURCE, state_dir=state_dir)
    assert SOURCE in source.question and "Keep customer identifiers as strings" in source.question
    assert not state_dir.exists()


def test_session_start_tracks_only_effective_global_rules(checkout: Path) -> None:
    source = checkout / SOURCE
    text = source.read_text().replace('"customer_app/importer.py"', '"**"')
    source.write_text(text)
    assert SOURCE in lookup_guidance(checkout, None).context
    source.write_text(text.replace("status: accepted", "status: proposed"))
    assert lookup_guidance(checkout, SOURCE) == Guidance()


def test_preview_respects_checkout_exclusions_and_inline_budget(checkout: Path) -> None:
    state_dir = checkout.parent / "private"
    state_dir.mkdir()
    policy = state_dir / "capture-policy.json"
    policy.write_text('{"exclude_patterns": ["docs/decisions/**"]}')
    assert lookup_guidance(checkout, SOURCE, state_dir=state_dir) == Guidance()
    policy.unlink()
    source = checkout / SOURCE
    source.write_text(source.read_text().replace("Keep customer identifiers", "ü" * 8000))
    reply = lookup_guidance(checkout, SOURCE, state_dir=state_dir)
    assert SOURCE in reply.question and "ü" not in reply.question
    assert "handoff ui" in reply.context
