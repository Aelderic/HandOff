"""A session remembers the source and wording it has actually received for each rule."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from handoff.adapters import guidance_cache
from handoff.application.agent_guidance import Guidance, Rule


@pytest.fixture
def deliver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Guidance], str]:
    monkeypatch.setattr(guidance_cache, "user_cache_path", lambda *a, **kw: tmp_path / "cache")

    def send(guidance: Guidance) -> str:
        with guidance_cache.delivery_context(
            tmp_path / "project", "claude", "session", guidance, restart=False
        ) as context:
            return context

    return send


def test_delivers_rule_revisions_and_reverts_independently(
    deliver: Callable[[Guidance], str],
) -> None:
    ids = Rule("ids", "decisions/ids.md", "Keep identifiers as strings.")
    dates = Rule("dates", "decisions/dates.md", "Keep UTC timestamps.")
    assert ids.wording in deliver(Guidance((ids,)))
    message = deliver(Guidance((ids, dates)))
    assert dates.wording in message and ids.wording not in message
    assert deliver(Guidance((ids,))) == deliver(Guidance((dates,))) == ""
    revised = replace(ids, wording="Use numeric identifiers.")
    assert revised.wording in deliver(Guidance((revised, dates)))
    assert ids.wording in deliver(Guidance((ids,)))
    moved = replace(ids, path="decisions/new-location.md")
    assert moved.path in deliver(Guidance((moved,)))
    rescoped = replace(moved, scopes=("api/**", "cli/**"))
    assert "Applies to: api/**, cli/**" in deliver(Guidance((rescoped,)))
    assert not deliver(Guidance((rescoped,)))


def test_replacement_and_rollback_keep_unrelated_receipts(
    deliver: Callable[[Guidance], str],
) -> None:
    old = Rule("original", "decisions/original.md", "Use digits.")
    new = Rule("replacement", "decisions/replacement.md", "Use strings.")
    other = Rule("reports", "decisions/reports.md", "Preserve report order.")
    initial = Guidance(
        (old, other), snapshot_id="first", effective_ids=frozenset((old.id, other.id))
    )
    replaced = Guidance(
        (new, other), snapshot_id="next", effective_ids=frozenset((new.id, other.id))
    )
    assert old.wording in deliver(initial)
    change = deliver(replaced)
    assert new.wording in change and other.wording not in change
    restored = deliver(initial)
    assert old.wording in restored and other.wording not in restored


def test_overflow_receipts_allow_later_full_wording(deliver: Callable[[Guidance], str]) -> None:
    original = Rule("a", "decisions/a.md", "Keep the original value.")
    longer = replace(original, wording="Keep the original value in exported reports. " * 4)
    other = Rule("b", "decisions/b.md", "Retain customer identifiers in reports. " * 4)
    # Each rule fits alone. Together they can only be referenced.
    oversized = Guidance((longer, other), budget=230)
    assert original.wording in deliver(Guidance((original,)))
    notice = deliver(oversized)
    assert notice and longer.wording not in notice and other.wording not in notice
    assert deliver(oversized) == ""
    # A reference to the revision invalidated the old full receipt; retrying
    # that revision after a revert must also show the reference again.
    assert original.wording in deliver(Guidance((original,)))
    assert deliver(oversized) == notice
    assert longer.wording in deliver(replace(oversized, rules=(longer,)))
    remaining = deliver(oversized)
    assert other.wording in remaining and longer.wording not in remaining
    assert deliver(oversized) == ""


def test_mixed_reply_stays_quiet_until_the_deferred_match_changes(
    deliver: Callable[[Guidance], str],
) -> None:
    short = Rule("b", "decisions/b.md", "Retain customer identifiers in reports. " * 4)
    long = Rule("a", "decisions/a.md", "Keep the original value in exported reports. " * 4)
    guidance = Guidance((long, short), budget=275)
    first = deliver(guidance)
    assert short.wording in first and "handoff decision show a" in first
    assert long.wording not in first
    assert deliver(guidance) == ""
    assert deliver(replace(guidance, rules=(short,))) == ""
    assert long.wording in deliver(replace(guidance, rules=(long,)))
    assert deliver(guidance) == ""
    revision = replace(long, wording="Keep leading zeroes.")
    changed = deliver(replace(guidance, rules=(revision, short)))
    assert revision.wording in changed and short.wording not in changed


def test_legacy_cache_and_failed_replacement_preserve_delivery(
    tmp_path: Path, deliver: Callable[[Guidance], str]
) -> None:
    directory = tmp_path / "cache/hooks"
    directory.mkdir(parents=True)
    with closing(sqlite3.connect(directory / "receipts.sqlite3")) as db:
        db.execute("CREATE TABLE seen (session BLOB, context BLOB, UNIQUE(session, context))")
        db.execute("INSERT INTO seen VALUES (?, ?)", (b"old-session", b"old-whole-message"))
        db.commit()
    rule = Rule("ids", "decisions/ids.md", "Keep original values.")
    original = Guidance((rule,))
    revised = Guidance((replace(rule, wording="Keep normalized values."),))
    assert rule.wording in deliver(original)
    with (
        pytest.raises(BrokenPipeError),
        guidance_cache.delivery_context(
            tmp_path / "project", "claude", "session", revised, restart=False
        ) as context,
    ):
        assert revised.rules[0].wording in context
        raise BrokenPipeError
    assert deliver(original) == ""
    assert revised.rules[0].wording in deliver(revised)


def test_rollback_repeats_the_source_reference_for_a_restored_rule(
    deliver: Callable[[Guidance], str],
) -> None:
    original = Rule("old", "decisions/old.md", "Keep identifiers as strings. " * 8)
    replacement = Rule("new", "decisions/new.md", "Use numeric identifiers.")
    previous = Guidance(
        (original,), budget=100, snapshot_id="before", effective_ids=frozenset({"old"})
    )
    updated = Guidance(
        (replacement,), budget=100, snapshot_id="after", effective_ids=frozenset({"new"})
    )
    reference = deliver(previous)
    assert original.path in reference and original.wording not in reference
    assert deliver(previous) == ""
    assert replacement.wording in deliver(updated)
    assert deliver(previous) == reference
    assert deliver(previous) == ""
