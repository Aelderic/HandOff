"""Check guidance selection, exact rule wording, byte limits and review evidence.

pytest covers named examples. Hypothesis generates varied Unicode rule text
to check that optional explanations never displace or alter required wording.
"""

import hashlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from handoff.domain.coverage import changed_paths, review_coverage
from handoff.domain.decisions import resolve_decisions
from handoff.domain.errors import BudgetTooSmall
from handoff.domain.evidence import evidence_freshness
from handoff.domain.selection import build_brief
from handoff.infrastructure.documents import parse_decision


def decision(
    scope: str = "customer_app/importer.py",
    body: str = "Keep 00123 as a string.\n",
    rationale: str = "Leading zeros distinguish customers.\n",
):
    """Parse an in-memory Markdown decision with controllable scope and text.

    The source path labels the record; no file is created at that path.
    """
    return parse_decision(
        "docs/decisions/ids.md",
        (
            "---\nschema_version: 1\nid: identifiers\nstatus: accepted\n"
            f"applies_to: ['{scope}']\nchecks: []\nsupersedes: []\n---\n"
            f"# Identifier semantics\n\n## Decision\n\n{body}\n## Rationale\n{rationale}"
        ).encode(),
    )


def test_matching_protected_body_survives_with_exact_source_and_digest() -> None:
    # The declared importer path makes this accepted rule mandatory. Check the
    # exact rule and source version, then independently calculate the brief size/hash.
    record = decision()
    result = build_brief("Edit importer", ["customer_app/importer.py"], resolve_decisions([record]))
    assert record.protected_text in result.text
    assert record.document_sha256 in result.text
    assert result.decision_versions[0]["source"] == record.path
    assert result.counters["utf8_bytes"] == len(result.text.encode())
    assert result.counters["text_sha256"] == hashlib.sha256(result.text.encode()).hexdigest()


def test_known_scope_does_not_pull_unrelated_decision_from_task_words() -> None:
    # The description shares decision keywords, but a declared reports-only scope
    # must take priority over the unknown-scope word-matching fallback.
    record = decision()
    result = build_brief(
        "Add report for identifiers and customers",
        ["customer_app/reports.py"],
        resolve_decisions([record]),
    )
    assert not result.decision_versions
    assert result.omitted_groups[0]["reason"] == "outside confirmed scope"


def test_unknown_scope_is_explicit_and_literal_discovery_is_labelled() -> None:
    # With no paths, shared title words can discover the rule. The brief must still
    # say that scope is unknown rather than claiming complete guidance coverage.
    result = build_brief("Review identifier semantics", [], resolve_decisions([decision()]))
    assert "Scope unknown" in result.text
    assert result.decision_versions
    assert result.counters["search_backend"] == "literal-lexical"


def test_global_guidance_is_mandatory_even_for_unknown_scope() -> None:
    record = decision(scope="**")
    result = build_brief("Build a report", [], resolve_decisions([record]))
    assert record.protected_text in result.text
    assert result.selected_groups[0]["reason"] == "global guidance"


def test_overflow_never_truncates_protected_text() -> None:
    # Repeat multibyte characters so the required rule exceeds the byte ceiling.
    # Returning a shortened brief would fail pytest.raises: overflow must be explicit.
    record = decision(body="禁止丢失前导零。\n" * 1000)
    with pytest.raises(BudgetTooSmall) as captured:
        build_brief("Edit importer", ["customer_app/importer.py"], resolve_decisions([record]))
    assert captured.value.details["required_size"] > 8000
    assert captured.value.details["decision_ids"] == ["identifiers"]
    assert "complete brief, including required decision guidance" in captured.value.message
    assert "increase the brief budget" not in captured.value.message


@given(
    # Short rules fit the test budget; accents/CJK characters exercise the gap
    # between character counts and UTF-8 bytes. Whitespace-only rules are invalid.
    st.text(alphabet="abcé中文\n ", min_size=1, max_size=100).filter(
        lambda value: bool(value.strip())
    )
)
def test_optional_material_cannot_break_limit_or_change_protected_text(body: str) -> None:
    # Hypothesis supplies varied nonblank rule text. The huge rationale should be
    # omitted while every generated protected rule remains exact and within budget.
    record = decision(body=body + "\n", rationale="Optional rationale.\n" * 1000)
    result = build_brief(
        # A smaller supported budget makes the oversized explanation easy to reject.
        "Edit importer",
        ["customer_app/importer.py"],
        resolve_decisions([record]),
        1800,
    )
    assert record.protected_text in result.text
    assert len(result.text.encode()) <= 1800
    assert any(group["kind"] == "supporting" for group in result.omitted_groups)


def test_identical_inputs_render_identical_text() -> None:
    decisions = resolve_decisions([decision()])
    one = build_brief("Edit importer", ["customer_app/importer.py"], decisions)
    two = build_brief("Edit importer", ["customer_app/importer.py"], decisions)
    assert one == two


def test_initial_gap_remains_after_supplement_and_policy_deletion() -> None:
    record = decision()
    records = resolve_decisions([record])
    versions = [{"decision_id": record.id, "document_sha256": record.document_sha256}]
    # The same version may be available now without ever being in the first brief.
    supplemented = review_coverage(["customer_app/importer.py"], records, records, [], versions)
    assert supplemented["missing_initial_guidance"]
    assert not supplemented["current_guidance_missing"]
    deleted = review_coverage(["customer_app/importer.py"], records, resolve_decisions([]), [], [])
    assert deleted["missing_initial_guidance"]
    assert deleted["policy_changed"][0]["change"] == "document_removed"


def test_scope_narrowing_keeps_baseline_obligation() -> None:
    # The current rule no longer covers the importer, but that cannot erase the
    # initial omission of the version that applied when work started.
    baseline = resolve_decisions([decision(scope="customer_app/**")])
    current = resolve_decisions([decision(scope="other/**")])
    result = review_coverage(["customer_app/importer.py"], baseline, current, [], [])
    assert result["missing_initial_guidance"]
    assert not result["current_guidance_missing"]
    assert result["policy_changed"][0]["change"] == "document_changed"


def entry(path: str, digest: str = "a", executable: bool = False) -> dict:
    """Build a minimal manifest entry; digest labels isolate comparison from hashing."""
    return {"path": path, "sha256": digest, "size": 1, "executable": executable}


def test_content_comparison_ignores_head_but_compares_modes_and_both_move_sides() -> None:
    # Moving old.py to new.py reports both names. A commit change alone does not
    # make dirty.md differ, while an executable-flag change is observable.
    baseline = {"files": [entry("dirty.md"), entry("old.py")], "head": "old"}
    current = {"files": [entry("dirty.md"), entry("new.py")], "head": "new"}
    assert changed_paths(baseline, current) == ["new.py", "old.py"]
    assert changed_paths({"files": [entry("a")]}, {"files": [entry("a", executable=True)]}) == ["a"]


def test_new_exclusions_are_unobserved_instead_of_deleted() -> None:
    # An excluded starting path was not inspected; absence is not proof of deletion.
    assert not changed_paths(
        {"files": [entry("secret.txt")]}, {"files": [], "unobserved": ["secret.txt"]}
    )


def test_freshness_is_separate_and_brief_inputs_cannot_establish_it() -> None:
    # Vary one identity at a time. None of these freshness assessments reruns the
    # check or rewrites its original passing verdict.
    run = {
        "snapshot_id": "abc",
        "decision_versions": [],
        "execution_fingerprint": "def",
        "verdict": "passed",
    }
    snapshot = {"snapshot_id": "abc", "kind": "project"}
    assert evidence_freshness(run, snapshot, [], "def") == "matches_recorded_inputs"
    assert evidence_freshness(run, {**snapshot, "snapshot_id": "new"}, [], "def") == "historical"
    assert evidence_freshness(run, snapshot, [], "helper-changed") == "historical"
    assert evidence_freshness(run, {**snapshot, "kind": "brief_inputs"}, [], "def") == "unknown"
    assert evidence_freshness(run, None, [], "def") == "unknown"
    assert run["verdict"] == "passed"


def test_no_decision_preparation_overflow_names_the_actual_brief_material() -> None:
    # The task description alone can exceed the ceiling; the error must identify
    # that material rather than blame nonexistent required decision text.
    with pytest.raises(BudgetTooSmall) as captured:
        build_brief("Report " * 1200, [], resolve_decisions([]))
    error = captured.value.as_dict()
    assert error["code"] == "budget_too_small"
    assert error["details"]["decision_ids"] == []
    assert error["details"]["required_size"] > error["details"]["limit"] == 8000
    assert "task description, paths and brief framing" in error["message"]
    assert "required decision guidance" not in error["message"]
    assert "Shorten the description or reduce the path list" in error["message"]
