"""Validated records for shared policy and captured decision versions.

Pydantic supplies field constraints and validation hooks; these models validate
shape without reading files or deciding whether a requirement is correct.
"""

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from handoff.domain.paths import compile_patterns

# IDs use lowercase ASCII segments; empty dash segments and leading digits fail.
Identifier = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$", max_length=100)
]
Status = Literal["proposed", "accepted", "deprecated"]


def validate_relative_path(value: str, *, pattern: bool = False) -> str:
    """Return an unchanged relative POSIX path, or raise ValueError.

    Literal paths identify files/directories; pattern=True also permits glob
    syntax and a trailing slash for a directory pattern. Neither form permits
    parent traversal. This validates spelling only, not existence on disk.
    """
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError("a nonempty project-relative path is required")
    # PathSpec trims patterns; reject whitespace that could conceal negation.
    if pattern and value != value.strip():
        raise ValueError("scope patterns cannot have surrounding whitespace")
    if value.startswith(("/", "\\", "!", "#")) or "\\" in value:
        raise ValueError("use a positive project-relative POSIX path")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("control characters are not allowed in paths")
    if re.match(r"^[A-Za-z]:", value):
        raise ValueError("absolute Windows paths are not allowed")
    parts = value.split("/")
    # A scope may name a directory; literal paths need one canonical spelling.
    if pattern and parts[-1] == "":
        parts = parts[:-1]
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("empty, current-directory and parent components are not allowed")
    # Brackets are portable filename characters, common in file-based routing.
    # Consumers of literal paths pass them to Git and the filesystem without globbing.
    if not pattern and any(char in value for char in "*?"):
        raise ValueError("a literal relative path is required")
    return value


class FrozenModel(BaseModel):
    """Reject misspelled fields and accidental reassignment after validation.

    Pydantic's frozen setting does not recursively freeze nested dictionaries.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class DecisionMetadata(FrozenModel):
    """Fields from a decision document's YAML header, before source text is added."""

    # Field limits bound accepted document structure; they are schema policy,
    # not measured workload optima. Only one replacement predecessor is supported.
    schema_version: Literal[1]
    id: Identifier
    status: Status
    # Scope patterns refer to affected project paths; checks/supersedes refer to IDs.
    applies_to: tuple[str, ...] = Field(min_length=1, max_length=100)
    checks: tuple[Identifier, ...] = ()
    supersedes: tuple[Identifier, ...] = Field(default=(), max_length=1)

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: Any) -> Any:
        """Require a real integer before Pydantic checks the supported literal."""
        # bool subclasses int; schema negotiation must also reject that coercion.
        if type(value) is not int:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("applies_to")
    @classmethod
    def valid_scopes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Reject duplicate/invalid scope patterns before any guidance is selected."""
        for value in values:
            validate_relative_path(value, pattern=True)
        if len(values) != len(set(values)):
            raise ValueError("duplicate scope patterns are not allowed")
        # Report malformed ranges as document errors before selection ever runs.
        try:
            compile_patterns(values)
        except (ValueError, re.error) as exc:
            raise ValueError(f"invalid scope pattern: {exc}") from exc
        return values

    @field_validator("checks", "supersedes")
    @classmethod
    def unique_names(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Reject repeated links while preserving the declared order."""
        if len(values) != len(set(values)):
            raise ValueError("duplicate identifiers are not allowed")
        return values


class DecisionVersion(DecisionMetadata):
    """A parsed document, identified by its full-file hash as well as its decision ID."""

    # path locates the Markdown source, not a code file named by applies_to.
    path: str
    document_sha256: str
    raw_text: str
    title: str
    # The Decision section is protected; the rest of the body is optional context.
    protected_text: str
    optional_text: str = ""

    @property
    def version_key(self) -> tuple[str, str]:
        """Keep topic identity stable while distinguishing every document edit."""
        return self.id, self.document_sha256


class DecisionSet(FrozenModel):
    """The result of resolving decisions, before selecting for a particular task.

    records preserves all documents; effective contains accepted, non-replaced
    guidance. findings retains non-blocking issues in inactive records.
    """

    records: tuple[DecisionVersion, ...] = ()
    effective: tuple[DecisionVersion, ...] = ()
    findings: tuple[dict[str, Any], ...] = ()


class CheckRecipe(FrozenModel):
    """Describe named unittest methods to run, rather than arbitrary shell commands."""

    runner: Literal["stdlib-unittest"] = "stdlib-unittest"
    # Packages name imports whose origins are checked; selectors name exact test methods.
    source_packages: tuple[str, ...] = Field(min_length=1, max_length=100)
    test_ids: tuple[str, ...] = Field(min_length=1, max_length=100)
    timeout_seconds: int = Field(default=30, ge=1, le=300, strict=True)

    @field_validator("source_packages", "test_ids")
    @classmethod
    def dotted_identifiers(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Validate name syntax only; the runner later checks actual import origins."""
        if len(values) != len(set(values)):
            raise ValueError("duplicate selectors or source packages are not allowed")
        for value in values:
            # Each dotted component must be a Python identifier; ASCII is explicit
            # because regex \w would otherwise also admit Unicode word characters.
            if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", value, re.ASCII):
                raise ValueError("selectors must be ASCII dotted Python identifiers")
        return values

    @field_validator("test_ids")
    @classmethod
    def exact_test_methods(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Require method-shaped selectors, leaving existence checks to execution."""
        if any(not value.startswith("tests.") or len(value.split(".")) < 4 for value in values):
            raise ValueError("use exact tests.module.Class.test_method identifiers")
        return values


class BriefConfig(FrozenModel):
    """Limit complete instruction text in UTF-8 bytes, not model tokens."""

    # Keep the supported ceiling aligned with selection.HARD_LIMIT and delivery checks.
    max_utf8_bytes: int = Field(default=8000, ge=1, le=8000, strict=True)
    # Automatic native guidance can have a smaller allowance than an explicit brief.
    max_hook_utf8_bytes: int = Field(default=2048, ge=1, le=8000, strict=True)


class ProjectConfig(FrozenModel):
    """Settings parsed from .handoff/config.toml, with defaults when it is absent.

    Check recipes may be shared through Git; approval and interpreter settings
    remain local. Saving a recipe here does not authorize its execution.
    """

    schema_version: Literal[1] = 1
    decision_dirs: tuple[str, ...] = Field(default=("docs/decisions",), min_length=1, max_length=20)
    brief: BriefConfig = Field(default_factory=BriefConfig)
    checks: dict[Identifier, CheckRecipe] = Field(default_factory=dict)

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: Any) -> Any:
        """Reject coercions such as True before checking the supported version."""
        if type(value) is not int:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("decision_dirs")
    @classmethod
    def valid_directories(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Keep literal directory prefixes canonical; this does not inspect disk."""
        for value in values:
            validate_relative_path(value)
        if len(values) != len(set(values)):
            raise ValueError("duplicate decision directories are not allowed")
        return values


class PreparedBrief(FrozenModel):
    """In-memory build_brief() result; the application adds IDs and saves it later."""

    text: str
    # Exact version links and inclusion/omission reasons become receipt fields.
    decision_versions: tuple[dict[str, str], ...]
    selected_groups: tuple[dict[str, str], ...]
    omitted_groups: tuple[dict[str, str], ...]
    counters: dict[str, Any]
    policy_version: str = "scope-extractive-v1"
