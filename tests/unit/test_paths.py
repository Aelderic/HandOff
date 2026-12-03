"""Check shared path matching for rule order, negation and unusual filenames."""

import re

import pytest

from handoff.domain.paths import compile_patterns


def test_iterable_forms_preserve_ordered_ignore_and_newline_matching() -> None:
    patterns = ["src/**", "!src/generated/**"]
    for source in (patterns, tuple(patterns), (pattern for pattern in patterns)):
        matcher = compile_patterns(source)
        assert matcher.match_file("src/odd\nname.py")
        assert not matcher.match_file("src/generated/output.py")
        assert not matcher.match_file("other/file.py")
    # Reversing patterns changes Git's last-matching-rule result, even after reuse.
    assert compile_patterns(reversed(patterns)).match_file("src/generated/output.py")


def test_invalid_patterns_fail_on_every_attempt() -> None:
    # A failed pattern compilation must not leave a cached matcher that later succeeds.
    for _ in range(2):
        with pytest.raises((ValueError, re.error)):
            compile_patterns(["src/[z-a]"])
