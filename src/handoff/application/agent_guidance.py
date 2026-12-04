"""Look up current decision wording for a native agent without starting a task."""

from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from handoff.application.context import (
    ObservationObjects,
    capture_inputs,
    decision_collection,
    default_state_dir,
)
from handoff.domain.decisions import is_global, matches_scope
from handoff.domain.errors import NotFound, UnsupportedInput
from handoff.domain.models import DecisionSet, ProjectConfig, validate_relative_path
from handoff.domain.selection import HARD_LIMIT
from handoff.infrastructure.agent_state import get_agent_state
from handoff.infrastructure.git import Checkout, register


@dataclass(frozen=True)
class Rule:
    id: str
    path: str
    wording: str
    scopes: tuple[str, ...] = ("**",)

    @property
    def block(self) -> str:
        return f"{self.path}\nApplies to: {', '.join(self.scopes)}\n{self.wording}"


def _join_within_budget(header: str, parts: Iterable[str], budget: int) -> str:
    """Count full UTF-8 parts, separators and header before joining the result."""
    size = len(header.encode("utf-8"))
    if size > budget:
        return ""
    lines = [header]
    for part in parts:
        size += 1 + len(part.encode("utf-8"))
        if size > budget:
            return ""
        lines.append(part)
    return "\n".join(lines)


@dataclass(frozen=True)
class RenderedGuidance:
    text: str = ""
    included_ids: frozenset[str] = frozenset()
    referenced_ids: frozenset[str] = frozenset()
    omitted_ids: frozenset[str] = frozenset()


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _render_index(
    rules: tuple[Rule, ...], budget: int, provider: str | None
) -> RenderedGuidance | None:
    """Include as many whole rules as fit beside the remaining retrieval commands."""
    header = "HandOff decisions"
    suffix = f" --provider {provider}" if provider else ""
    command = "handoff decision show "
    index = f"Read with `{command}ID{suffix}`:"
    # The shared command costs a fixed number of bytes, however many IDs follow.
    index_size = _size(index) + sum(1 + _size(r.id) for r in rules)
    ranked = sorted((_size(r.block) - _size(r.id), i) for i, r in enumerate(rules))
    mixed_size = _size(header) + 1 + index_size
    single_lookup_saving = _size(index) + 1 - _size(command + suffix)
    count = 0
    for n, (cost, _) in enumerate(ranked[:-1], start=1):
        mixed_size += cost
        # A single remaining ID fits directly in the command.
        saving = single_lookup_saving if n == len(rules) - 1 else 0
        if mixed_size - saving <= budget:
            count = n
    included = {rules[i].id for _, i in ranked[:count]}
    deferred = [r for r in rules if r.id not in included]
    lines = [header, *(r.block for r in rules if r.id in included)] if included else []
    if len(deferred) == 1:
        rule = deferred[0]
        lookups = [(f"{command}{rule.id}{suffix}", f"\nSource: {rule.path}")]
    else:
        lines.append(index)
        lookups = [(r.id, f" ({r.path})") for r in deferred]
    remaining = budget - _size("\n".join([*lines, *(cmd for cmd, _ in lookups)]))
    if remaining < 0:
        return None
    # Keep the source discoverable when it fits beside the direct lookup.
    for locator, source in lookups:
        if _size(source) <= remaining:
            locator += source
            remaining -= _size(source)
        lines.append(locator)
    return RenderedGuidance(
        "\n".join(lines), frozenset(included), frozenset(r.id for r in deferred)
    )


def _render_without_index(
    rules: tuple[Rule, ...], budget: int, ids: frozenset[str], preview: str
) -> RenderedGuidance:
    """Make omissions visible when even the ID and source indexes exceed the ceiling."""
    browse = f"{len(rules)} matched. List IDs with `{preview}`."
    if _size(browse) > budget:
        browse = "handoff ui"
    remaining = budget - _size(browse)
    if remaining < 0:
        return RenderedGuidance(omitted_ids=ids)
    included = set()
    for rule in sorted(rules, key=lambda r: _size(r.block)):
        cost = 1 + _size(rule.block)
        if cost > remaining:
            break
        included.add(rule.id)
        remaining -= cost
    body = "\n".join([*(r.block for r in rules if r.id in included), browse])
    return RenderedGuidance(body, frozenset(included), omitted_ids=ids - included)


@dataclass(frozen=True)
class Guidance:
    rules: tuple[Rule, ...] = ()
    question: str = ""
    budget: int = HARD_LIMIT
    snapshot_id: str = ""
    effective_ids: frozenset[str] = frozenset()
    provider: str | None = None
    has_edit_paths: bool = False

    def render(self, rules: tuple[Rule, ...]) -> RenderedGuidance:
        """Reserve a lookup for every match before spending spare bytes on exact wording."""
        if not rules:
            return RenderedGuidance()
        header = "HandOff decisions"
        ids = frozenset(r.id for r in rules)
        body = _join_within_budget(header, (r.block for r in rules), self.budget)
        if body:
            return RenderedGuidance(body, included_ids=ids)

        indexed = _render_index(rules, self.budget, self.provider)
        if indexed is not None:
            return indexed
        paths = _join_within_budget(
            "Read the Decision section in", (r.path for r in rules), self.budget
        )
        if paths:
            return RenderedGuidance(paths, referenced_ids=ids)
        preview = "handoff agent preview"
        if self.provider:
            preview += f" --provider {self.provider}"
        if self.has_edit_paths:
            preview += " --path FILE"
        return _render_without_index(rules, self.budget, ids, preview)

    @property
    def context(self) -> str:
        return self.render(self.rules).text


def _review_question(sources: list[Rule], budget: int) -> str:
    if not sources:
        return ""
    prompt = (
        "Change this accepted decision?"
        if len(sources) == 1
        else f"Change these {len(sources)} accepted decisions?"
    )
    # The guard must still ask for review when even a source path exceeds the
    # model's context budget. Its label is shown in the host's permission UI.
    return (
        _join_within_budget(prompt, (r.block for r in sources), budget)
        or _join_within_budget(prompt, (r.path for r in sources), budget)
        or prompt
    )


def _edits_source(root: Path, source: str, paths: set[str]) -> bool:
    if source in paths:
        return True
    for path in paths:
        if path.casefold() == source.casefold():
            # Volumes on macOS and Windows can differ in case sensitivity.
            with suppress(FileNotFoundError):
                if (root / path).samefile(root / source):
                    return True
    return False


def _observe_decisions(
    checkout: Checkout, state_dir: Path | None, provider: str | None
) -> tuple[str, ProjectConfig, DecisionSet] | None:
    """Read one policy-filtered catalogue without retaining any project files."""
    if state_dir is None and provider is not None:
        state_dir = get_agent_state(checkout, provider)
        if state_dir is not None and not state_dir.is_dir():
            return None
    objects = ObservationObjects()
    snapshot = capture_inputs(
        checkout, (state_dir or default_state_dir(checkout)).resolve(), objects, kind="brief_inputs"
    )
    config, decisions = decision_collection(snapshot, objects)
    return snapshot["snapshot_id"], config, decisions


def decision_wording(
    root: Path, decision_id: str, *, state_dir: Path | None = None, provider: str | None = None
) -> str:
    """Retrieve the original Decision section for an effective, visible ID."""
    observation = _observe_decisions(register(root), state_dir, provider)
    if observation is not None:
        _, _, decisions = observation
        for record in decisions.effective:
            if record.id == decision_id:
                return record.protected_text
    raise NotFound("No effective decision with that ID is available in this checkout.")


def lookup_guidance(
    root: Path,
    path: str | tuple[str, ...] | None,
    *,
    state_dir: Path | None = None,
    provider: str | None = None,
    checkout: Checkout | None = None,
) -> Guidance:
    """Resolve all files in one structured edit against the same version of the rules."""
    inputs = (path,) if isinstance(path, str) else path or ()
    try:
        for item in inputs:
            validate_relative_path(item)
    except ValueError as exc:
        raise UnsupportedInput(str(exc)) from exc
    if checkout is None:
        checkout = register(root)
    base = root.resolve().relative_to(checkout.root)
    paths = {(base / item).as_posix() for item in inputs}
    observation = _observe_decisions(checkout, state_dir, provider)
    if observation is None:
        return Guidance()
    snapshot_id, config, decisions = observation
    budget = min(config.brief.max_utf8_bytes, config.brief.max_hook_utf8_bytes)
    rules: list[Rule] = []
    sources: list[Rule] = []
    for record in decisions.effective:
        is_source = _edits_source(checkout.root, record.path, paths)
        if is_source or is_global(record) or any(matches_scope(record, item) for item in paths):
            rule = Rule(record.id, record.path, record.protected_text, record.applies_to)
            rules.append(rule)
            if is_source:
                sources.append(rule)
    return Guidance(
        rules=tuple(rules),
        question=_review_question(sources, budget),
        budget=budget,
        snapshot_id=snapshot_id,
        effective_ids=frozenset(record.id for record in decisions.effective),
        provider=provider,
        has_edit_paths=bool(paths),
    )
