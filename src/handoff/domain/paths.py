"""Compile pinned Git-style patterns for every supported POSIX filename."""

import re
from collections.abc import Iterable
from functools import lru_cache

from pathspec import PathSpec
from pathspec.patterns import GitWildMatchPattern


def compile_patterns(patterns: Iterable[str]) -> PathSpec:
    """Let recursive wildcards span newlines in Git's NUL-delimited paths.

    Accept pattern strings and return a shared matcher that callers must treat as
    read-only. Invalid patterns raise the library's validation/regex error for
    the caller to translate.
    PathSpec supplies Git matching rules so scopes and exclusions share one API.

    PathSpec 0.12.1 generates ``.`` for recursive wildcards. Its default regex
    flags otherwise make scopes, capture exclusions and post-run eligibility
    disagree about filenames containing a newline.
    """
    # Validation and matching use the same ordered key, so parsing metadata and
    # constructing its full version do not compile each scope again. Only the
    # patterns are cached; current files and decision collections are still read.
    return _compiled_patterns(tuple(patterns))


# Bound retained pattern sets so repeated matching can reuse compilation without
# keeping every pattern ever encountered. This is a cache size, not a file limit.
@lru_cache(maxsize=2048)
def _compiled_patterns(patterns: tuple[str, ...]) -> PathSpec:
    """Retain bounded successful compilations; callers must not mutate matchers."""
    spec = PathSpec.from_lines("gitwildmatch", patterns)
    for pattern in spec.patterns:
        if isinstance(pattern, GitWildMatchPattern) and pattern.regex is not None:
            # Preserve existing flags and add DOTALL so a regex dot includes newlines.
            pattern.regex = re.compile(pattern.regex.pattern, pattern.regex.flags | re.DOTALL)
    return spec
