"""Check decision parsing, path scope and replacement history.

pytest covers invalid documents and ambiguous links. Hypothesis varies decision
statuses along replacement chains to check order-independent resolution.
"""

import hashlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from handoff.domain.decisions import effective_state, matches_scope, resolve_decisions
from handoff.domain.errors import ConfigError, InvalidDecisionSet
from handoff.infrastructure.documents import parse_config, parse_decision


def document(
    decision_id: str = "customer-identifiers",
    status: str = "accepted",
    scope: str = "customer_app/**",
    supersedes: str = "[]",
    checks: str = "[]",
    body: str = "Keep identifiers as strings.\nDo not remove leading zeros.\n",
) -> bytes:
    """Build raw decision bytes; link arguments are YAML fragments for test cases."""
    return (
        f"---\nschema_version: 1\nid: {decision_id}\nstatus: {status}\n"
        f"applies_to: ['{scope}']\nchecks: {checks}\nsupersedes: {supersedes}\n"
        f"---\n# Preserve customer identifiers\n\n## Decision\n\n{body}"
        "\n## Rationale\nIdentifiers are labels.\n"
    ).encode()


def parse(**kwargs: str):  # type: ignore[no-untyped-def]
    """Return a validated fixture version while varying selected document fields."""
    return parse_decision("docs/decisions/identifiers.md", document(**kwargs))


def test_exact_crlf_body_and_full_document_digest() -> None:
    # Preserve original line endings as well as wording; the hash covers all bytes.
    raw = document().replace(b"\n", b"\r\n")
    record = parse_decision("docs/decisions/identifiers.md", raw)
    assert (
        record.protected_text
        == "\r\nKeep identifiers as strings.\r\nDo not remove leading zeros.\r\n\r\n"
    )
    assert record.document_sha256 == hashlib.sha256(raw).hexdigest()
    assert record.raw_text.encode() == raw


def test_fenced_nested_and_quoted_headings_are_not_boundaries() -> None:
    # Heading-like text in code/quotes must not end the protected Decision section.
    record = parse(
        body="Keep identifiers.\n\n```md\n## Decision\n## Rationale\n```\n\n> ## Rationale\n> Still protected.\n\n### Detail\nKeep zeros.\n"
    )
    assert "## Rationale\n```" in record.protected_text
    assert "> Still protected." in record.protected_text
    assert "### Detail\nKeep zeros." in record.protected_text
    assert "Identifiers are labels." not in record.protected_text


@pytest.mark.parametrize(
    "change",
    [
        lambda raw: raw.replace(
            b"id: customer-identifiers", b"id: customer-identifiers\nid: duplicate"
        ),
        lambda raw: raw.replace(b"schema_version: 1", b"schema_version: 1\ntypo: true"),
        lambda raw: raw.replace(
            b"checks: []\nsupersedes: []", b"checks: &shared []\nsupersedes: *shared"
        ),
        lambda raw: raw.replace(b"checks: []", b"checks: []\n<<: {status: accepted}"),
        lambda raw: raw.replace(b"status: accepted", b"status: superseded"),
        lambda raw: raw.replace(b"schema_version: 1", b"schema_version: true"),
        lambda raw: raw.replace(b"schema_version: 1", b"schema_version: '1'"),
        lambda raw: raw.replace(b"## Rationale", b"## Decision"),
        lambda raw: raw.replace(b"## Decision", b"> ## Decision"),
    ],
)
def test_invalid_structure_is_rejected(change) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(InvalidDecisionSet):
        parse_decision("docs/decisions/identifiers.md", change(document()))


@pytest.mark.parametrize(
    "scope",
    [
        "/etc/passwd",
        "../outside",
        "src/../outside",
        "!src/**",
        "#src",
        "C:/outside",
        "src//file",
        "src/./file",
        "src\\file",
        "src/\x01file",
    ],
)
def test_unsafe_scope_is_rejected(scope: str) -> None:
    with pytest.raises(InvalidDecisionSet):
        parse(scope=scope)


@pytest.mark.parametrize("raw", [b"not frontmatter", b"---\nid: x", b"\xff", b"x" * 262145])
def test_bounded_utf8_documents(raw: bytes) -> None:
    with pytest.raises(InvalidDecisionSet):
        parse_decision("docs/decisions/a.md", raw)


def test_scopes_use_pinned_pathspec_matching() -> None:
    record = parse()
    assert matches_scope(record, "customer_app/importer.py")
    assert matches_scope(record, "customer_app/nested/importer.py")
    assert not matches_scope(record, "other/customer_app/importer.py")
    assert matches_scope(parse(scope="**"), "anything.py")
    assert not matches_scope(parse(scope="customer_app/importer.py"), "customer_app/reports.py")


def test_duplicate_ids_fail_collection_validation() -> None:
    one = parse()
    two = parse_decision("renamed.md", document())
    with pytest.raises(InvalidDecisionSet, match="Duplicate"):
        resolve_decisions([one, two])


def test_proposed_replacement_does_not_retire_accepted_record() -> None:
    a = parse(decision_id="a")
    b = parse(decision_id="b", status="proposed", supersedes="[a]")
    result = resolve_decisions([a, b])
    assert [item.id for item in result.effective] == ["a"]


def test_deprecating_successor_does_not_reactivate_predecessor() -> None:
    # A deprecated replacement retires the old rule without becoming active itself.
    a = parse(decision_id="a")
    b = parse(decision_id="b", status="deprecated", supersedes="[a]")
    result = resolve_decisions([a, b])
    assert not result.effective
    assert effective_state(a, result) == "superseded"
    assert effective_state(b, result) == "deprecated"


def test_cycle_and_missing_target_are_rejected() -> None:
    a = parse(decision_id="a", supersedes="[b]")
    with pytest.raises(InvalidDecisionSet, match="missing"):
        resolve_decisions([a])
    b = parse(decision_id="b", supersedes="[a]")
    with pytest.raises(InvalidDecisionSet, match="cycle"):
        resolve_decisions([a, b])


def test_competing_retiring_replacements_require_review() -> None:
    a = parse(decision_id="a")
    b = parse(decision_id="b", supersedes="[a]")
    c = parse(decision_id="c", supersedes="[a]", status="deprecated")
    with pytest.raises(InvalidDecisionSet, match="Competing"):
        resolve_decisions([a, b, c])


def test_undefined_checks_only_block_effective_accepted_records() -> None:
    # An active rule cannot refer to an undefined check. Once replaced, that same
    # record stays inspectable as history with a non-blocking finding.
    a = parse(decision_id="a", checks="[missing]")
    with pytest.raises(InvalidDecisionSet, match="undefined"):
        resolve_decisions([a], checks=[])
    b = parse(decision_id="b", supersedes="[a]")
    result = resolve_decisions([a, b], checks=[])
    assert [item.id for item in result.effective] == ["b"]
    assert result.findings[0]["checks"] == ["missing"]


@given(st.lists(st.sampled_from(["accepted", "deprecated", "proposed"]), min_size=1, max_size=15))
def test_chain_resolution_does_not_depend_on_input_order(statuses: list[str]) -> None:
    # Each generated record replaces its predecessor; only declared statuses vary.
    records = [
        parse(
            decision_id=f"d{index}", status=status, supersedes=f"[d{index - 1}]" if index else "[]"
        )
        for index, status in enumerate(statuses)
    ]
    forward = resolve_decisions(records)
    backward = resolve_decisions(reversed(records))
    assert forward == backward
    for index, record in enumerate(records):
        # This independent oracle asks whether any later link retires this ancestor.
        retired = any(status != "proposed" for status in statuses[index + 1 :])
        assert (record in forward.effective) == (record.status == "accepted" and not retired)


def test_valid_config_and_strict_recipe() -> None:
    config = parse_config(b"""schema_version = 1
[checks.leading-zeros]
runner = "stdlib-unittest"
source_packages = ["customer_app"]
test_ids = ["tests.test_customer_ids.CustomerIDTests.test_preserves_leading_zeros"]
""")
    assert config.checks["leading-zeros"].timeout_seconds == 30
    with pytest.raises(ConfigError):
        parse_config(b"schema_version = 1\nunknown = true\n")
    with pytest.raises(ConfigError):
        parse_config(b"[brief]\nmax_utf8_bytes = 9000\n")
    with pytest.raises(ConfigError):
        parse_config(b"""schema_version = 1
[checks.bad]
runner = "shell"
source_packages = ["customer_app"]
test_ids = ["tests.test_customer_ids"]
""")


def test_observed_posix_filenames_can_contain_line_breaks() -> None:
    assert matches_scope(parse(scope="customer_app/**"), "customer_app/odd\nname.py")
    assert matches_scope(parse(scope="**"), "odd\\name.py")


def test_unicode_separator_is_protected_source_text_not_a_line_boundary() -> None:
    record = parse(body="Keep one\u2028and two labels.\n")
    assert record.protected_text == "\nKeep one\u2028and two labels.\n\n"


@pytest.mark.parametrize("scope", ["[z-a]", "customer_app/[z-a]", "customer_app//"])
def test_invalid_scope_patterns_fail_at_document_boundary(scope: str) -> None:
    with pytest.raises(InvalidDecisionSet):
        parse(scope=scope)


@pytest.mark.parametrize("directory", ["docs/decisions/", "docs/decisions//"])
def test_literal_decision_directories_reject_trailing_separators(directory: str) -> None:
    with pytest.raises(ConfigError):
        parse_config(f'schema_version = 1\ndecision_dirs = ["{directory}"]\n'.encode())


def test_positive_directory_scope_keeps_gitwildmatch_semantics() -> None:
    record = parse(scope="customer_app/")
    assert matches_scope(record, "customer_app/importer.py")
    assert not matches_scope(record, "other/importer.py")
