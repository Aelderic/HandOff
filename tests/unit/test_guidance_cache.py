"""Remember the most recently delivered guidance in each agent conversation."""

from pathlib import Path

import pytest

from handoff.adapters import guidance_cache


def test_reverted_guidance_is_shown_after_a_different_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        guidance_cache, "user_cache_path", lambda *args, **kwargs: tmp_path / "cache"
    )
    checkout = tmp_path / "project"

    def deliver(text: str) -> bool:
        with guidance_cache.delivery_needed(
            checkout, "claude", "session", text, restart=False
        ) as needed:
            return needed

    assert deliver("Keep identifiers as strings.")
    assert not deliver("Keep identifiers as strings.")
    assert deliver("Use numeric identifiers.")
    assert deliver("Keep identifiers as strings.")
    assert not deliver("Keep identifiers as strings.")
