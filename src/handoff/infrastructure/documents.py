"""Bounded safe document parsing with exact original Markdown source slices.

PyYAML reads metadata with a restricted loader; Pydantic validates its schema.
markdown-it-py supplies structural line maps, while hashlib identifies raw bytes.
The standard-library tomllib handles shared configuration without another parser.
"""

import hashlib
import re
import tomllib
from typing import Any

import yaml
from markdown_it import MarkdownIt
from pydantic import ValidationError
from yaml.nodes import MappingNode
from yaml.tokens import AliasToken, AnchorToken

from handoff.domain.errors import ConfigError, InvalidDecisionSet
from handoff.domain.models import (
    DecisionMetadata,
    DecisionVersion,
    ProjectConfig,
    validate_relative_path,
)

# Separate input ceilings keep document, YAML-header and TOML parsing bounded.
# These are supported format limits; the brief's smaller text budget is separate.
MAX_DOCUMENT_BYTES = 256 * 1024
MAX_FRONTMATTER_BYTES = 32 * 1024
MAX_CONFIG_BYTES = 64 * 1024


class _UniqueLoader(yaml.SafeLoader):
    """Use safe YAML parsing and reject duplicate keys rather than choosing a winner."""


def _mapping(loader: _UniqueLoader, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
    """Construct one YAML mapping, rejecting duplicate, merge, or non-string keys."""
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ValueError("metadata keys must be strings")
        if key == "<<":
            raise ValueError("YAML merge keys are not supported")
        if key in result:
            raise ValueError(f"duplicate metadata key: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


# Change mapping construction only for our loader, leaving PyYAML's global loader alone.
_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_decision(path: str, raw_bytes: bytes) -> DecisionVersion:
    """Validate metadata, locate real headings, then retain original source slices.

    Input is a project-relative source path and captured UTF-8 bytes. Return
    a DecisionVersion; malformed metadata, sections, encoding, or limits raise
    InvalidDecisionSet with that source path attached.

    Markdown tokens supply section boundaries; they never supply replacement
    wording. Hashing the full input and slicing its decoded lines keeps receipts
    tied to the bytes that were captured, including original line endings.
    """
    try:
        validate_relative_path(path)
        if len(raw_bytes) > MAX_DOCUMENT_BYTES:
            raise ValueError(f"decision exceeds {MAX_DOCUMENT_BYTES} bytes")
        raw_text = raw_bytes.decode("utf-8", errors="strict")
        # CommonMark line maps normalize CRLF and CR, but do not treat
        # Unicode paragraph separators or vertical tabs as source newlines.
        # Zero-width splits retain terminators; the lookahead keeps CRLF together.
        lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", raw_text)
        if not lines or lines[0].rstrip("\r\n") != "---":
            raise ValueError("YAML frontmatter must start on the first line")
        end = next(
            (index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == "---"), None
        )
        if end is None:
            raise ValueError("YAML frontmatter has no closing delimiter")
        metadata_text = "".join(lines[1:end])
        if len(metadata_text.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
            raise ValueError("YAML frontmatter is too large")
        # SafeLoader rejects Python-object tags. Our loader and the checks below
        # also reject duplicate keys, aliases and anchors instead of resolving
        # ambiguous/shared metadata before schema validation.
        if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(metadata_text)):
            raise ValueError("YAML aliases and anchors are not supported")
        metadata = yaml.load(metadata_text, Loader=_UniqueLoader)
        if not isinstance(metadata, dict):
            raise ValueError("YAML frontmatter must be a mapping")
        fields = DecisionMetadata.model_validate(metadata)
        # Token indexes now address body_lines directly, without frontmatter offsets.
        body_lines = lines[end + 1 :]
        body = "".join(body_lines)
        tokens = MarkdownIt("commonmark", {"html": False}).parse(body)
        # Entries are (tag, title, first line, line after the heading).
        headings: list[tuple[str, str, int, int]] = []
        title = fields.id
        for index, token in enumerate(tokens):
            # Level zero excludes quoted/list headings; fences are not headings.
            if token.type != "heading_open" or token.level != 0 or token.map is None:
                continue
            inline = tokens[index + 1]
            heading_text = inline.content.strip()
            headings.append((token.tag, heading_text, token.map[0], token.map[1]))
            if token.tag == "h1" and title == fields.id:
                title = heading_text
        decision_headings = [
            entry for entry in headings if entry[0] == "h2" and entry[1] == "Decision"
        ]
        if len(decision_headings) != 1:
            raise ValueError("exactly one top-level H2 Decision section is required")
        heading = decision_headings[0]
        boundary = next(
            (entry[2] for entry in headings if entry[2] > heading[2] and entry[0] in ("h1", "h2")),
            len(body_lines),
        )
        # H3 detail stays protected; only the next peer H2 or outer H1 ends it.
        # Only the Decision section is mandatory wording for brief construction.
        # Keep exact original lines so rendering cannot silently rewrite the rule.
        protected_text = "".join(body_lines[heading[3] : boundary])
        if not protected_text.strip():
            raise ValueError("the Decision section must contain protected wording")
        # Other body text (title, rationale, rejected alternatives, etc.) is optional
        # supporting material. build_brief() adds it only after selected rules fit.
        optional_text = "".join(body_lines[: heading[2]] + body_lines[boundary:])
        return DecisionVersion(
            **fields.model_dump(),
            path=path,
            document_sha256=hashlib.sha256(raw_bytes).hexdigest(),
            raw_text=raw_text,
            title=title,
            protected_text=protected_text,
            optional_text=optional_text,
        )
    except (ValueError, UnicodeError, yaml.YAMLError, ValidationError, RecursionError) as exc:
        raise InvalidDecisionSet(f"Invalid decision {path}: {exc}", {"path": path}) from exc


def parse_config(raw_bytes: bytes) -> ProjectConfig:
    """Return ProjectConfig from captured UTF-8 TOML, or raise ConfigError.

    Require the explicit schema version before model defaults can mask its absence.
    This parser validates shared policy only; it does not load local trust/settings.
    """
    try:
        if len(raw_bytes) > MAX_CONFIG_BYTES:
            raise ValueError("configuration exceeds the supported size")
        values = tomllib.loads(raw_bytes.decode("utf-8", errors="strict"))
        if "schema_version" not in values:
            raise ValueError("schema_version is required")
        return ProjectConfig.model_validate(values)
    except (ValueError, UnicodeError, ValidationError) as exc:
        raise ConfigError(f"Invalid .handoff/config.toml: {exc}") from exc
