"""Native agents read the same accepted rule versions without creating a task."""

import shutil
import subprocess
from pathlib import Path

import pytest

from handoff.application import App
from handoff.application.agent_guidance import Guidance, Rule, lookup_guidance
from handoff.infrastructure.git import register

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
    assert not lookup_guidance(checkout, None, state_dir=state_dir).context
    assert not lookup_guidance(checkout, "notes.txt", state_dir=state_dir).context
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
    draft = lookup_guidance(checkout, SOURCE)
    assert draft.snapshot_id and not draft.effective_ids and not draft.rules


def test_route_with_literal_brackets_receives_scoped_guidance(checkout: Path) -> None:
    source = checkout / SOURCE
    source.write_text(source.read_text().replace("customer_app/importer.py", "app/users/**"))
    context = lookup_guidance(checkout, "app/users/[id]/page.tsx").context
    assert SOURCE in context and "Applies to: app/users/**" in context
    assert not lookup_guidance(checkout, "app/groups/[id]/page.tsx").rules


def test_multi_file_edit_returns_each_rule_once_and_previews_all_edited_records(
    checkout: Path,
) -> None:
    second = "docs/decisions/report-labels.md"
    (checkout / second).write_text(
        (checkout / SOURCE)
        .read_text()
        .replace("id: customer-identifiers", "id: report-labels")
        .replace("customer_app/importer.py", "customer_app/reports.py")
        .replace("Keep customer identifiers as strings.", "Use stable report labels.")
    )
    paths = ("customer_app/importer.py", SOURCE, "customer_app/reports.py", second, SOURCE)
    result = lookup_guidance(checkout, paths)
    assert lookup_guidance(checkout, paths, checkout=register(checkout)) == result
    assert result.effective_ids == {"customer-identifiers", "report-labels"}
    for text in ("Keep customer identifiers as strings.", "Use stable report labels."):
        assert result.context.count(text) == result.question.count(text) == 1
    assert SOURCE in result.question and second in result.question
    assert lookup_guidance(checkout, tuple(reversed(paths))) == result


def test_preview_respects_checkout_exclusions_and_inline_budget(checkout: Path) -> None:
    state_dir = checkout.parent / "private"
    state_dir.mkdir()
    policy = state_dir / "capture-policy.json"
    policy.write_text('{"exclude_patterns": ["docs/decisions/**"]}')
    assert not lookup_guidance(checkout, SOURCE, state_dir=state_dir).rules
    policy.unlink()
    source = checkout / SOURCE
    source.write_text(source.read_text().replace("Keep customer identifiers", "ü" * 8000))
    reply = lookup_guidance(checkout, SOURCE, state_dir=state_dir)
    assert SOURCE in reply.question and "ü" not in reply.question
    assert SOURCE in reply.context and "ü" not in reply.context


def test_rendering_counts_all_utf8_bytes_and_can_deliver_a_narrower_match_in_full() -> None:
    first = Rule("first", "decisions/one.md", "\r\nKeep café IDs.\r\n")
    second = Rule("second", "decisions/two.md", "Preserve the local name.\n" * 10)
    rules = (second, first)
    full = Guidance().render(rules)
    assert full.included_ids == {"first", "second"} and not full.referenced_ids
    assert first.wording in full.text and second.wording in full.text
    limit = len(full.text.encode("utf-8"))
    assert Guidance(budget=limit).render(rules) == full

    command = "handoff decision show second --provider codex"
    exact = f"HandOff decisions\n{first.block}\n{command}"
    limit = len(exact.encode("utf-8"))
    mixed = Guidance(budget=limit, provider="codex").render(rules)
    assert mixed.text == exact and mixed.included_ids == {"first"}
    assert mixed.referenced_ids == {"second"} and not mixed.omitted_ids
    smaller = Guidance(budget=limit - 1, provider="codex").render(rules)
    assert smaller.referenced_ids == {"first", "second"} and not smaller.included_ids
    assert len(smaller.text.encode("utf-8")) <= limit - 1

    for budget in (40, 10, 1):
        hint = Guidance(budget=budget).render(rules)
        assert hint.omitted_ids == {"first", "second"} and len(hint.text.encode()) <= budget
        assert ("handoff ui" in hint.text) == (budget >= 10)


@pytest.mark.parametrize(
    ("provider", "edit", "command"),
    [
        (None, False, "handoff agent preview"),
        ("codex", True, "handoff agent preview --provider codex --path FILE"),
    ],
)
def test_oversized_index_inlines_what_fits_and_identifies_how_to_find_all_matches(
    provider: str | None,
    edit: bool,
    command: str,
) -> None:
    rules = (Rule("short", "d/a.md", "Keep IDs."),) + tuple(
        Rule(f"very-long-record-{i}", f"decisions/long-record-{i}.md", "A long rule. " * 20)
        for i in range(12)
    )
    result = Guidance(budget=120, provider=provider, has_edit_paths=edit).render(rules)
    assert result.included_ids == {"short"} and rules[0].wording in result.text
    assert result.omitted_ids == {r.id for r in rules[1:]} and not result.referenced_ids
    assert "13 matched" in result.text and f"`{command}`" in result.text
    assert len(result.text.encode()) <= 120


def test_native_hook_has_its_own_allowance_within_the_project_ceiling(checkout: Path) -> None:
    path = "customer_app/importer.py"
    source = checkout / SOURCE
    wording = "Preserve leading zeros in the exported customer identifier. " * 40
    source.write_text(source.read_text().replace("Keep customer identifiers as strings.", wording))
    default = lookup_guidance(checkout, path)
    assert default.budget == 2048 and SOURCE in default.context and wording not in default.context

    app = App(checkout, state_dir=checkout.parent / "state")
    app.start_task("Update the customer importer", [path])
    assert wording in app.prepare_task()["text"]

    config = checkout / ".handoff/config.toml"
    config.write_text(config.read_text().replace("[brief]", "[brief]\nmax_hook_utf8_bytes = 4000"))
    assert wording in lookup_guidance(checkout, path).context
    config.write_text(config.read_text().replace("max_utf8_bytes = 8000", "max_utf8_bytes = 64"))
    capped = lookup_guidance(checkout, path)
    assert capped.budget == 64 and len(capped.context.encode("utf-8")) <= 64
