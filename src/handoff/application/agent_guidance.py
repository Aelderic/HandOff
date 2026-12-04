"""Look up current decision wording for a native agent without starting a task."""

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
from handoff.domain.models import validate_relative_path
from handoff.infrastructure.agent_state import get_agent_state
from handoff.infrastructure.git import register


@dataclass(frozen=True)
class Guidance:
    context: str = ""
    question: str = ""


def _bounded(text: str, fallback: str, budget: int) -> str:
    """Use a reference when complete wording will not fit. Never clip a project rule."""
    for candidate in (text, fallback):
        if len(candidate.encode("utf-8")) <= budget:
            return candidate
    return ""


def lookup_guidance(
    root: Path, path: str | None, *, state_dir: Path | None = None, provider: str | None = None
) -> Guidance:
    """Match a structured edit path, or return only global rules at session start."""
    if path is not None:
        validate_relative_path(path)
    checkout = register(root)
    if path is not None:
        path = (root.resolve() / path).relative_to(checkout.root).as_posix()
    if state_dir is None and provider is not None:
        state_dir = get_agent_state(checkout, provider)
        if state_dir is not None and not state_dir.is_dir():
            return Guidance()
    objects = ObservationObjects()
    snapshot = capture_inputs(
        checkout, (state_dir or default_state_dir(checkout)).resolve(), objects, kind="brief_inputs"
    )
    config, decisions = decision_collection(snapshot, objects)
    budget = config.brief.max_utf8_bytes
    entries: list[str] = []
    question = ""
    for record in decisions.effective:
        source = f"{record.title} ({record.path})"
        preview = f"{source}\n{record.protected_text}"
        is_source = path == record.path
        if path and not is_source and path.casefold() == record.path.casefold():
            # Respect the checkout filesystem's case sensitivity, including macOS volumes.
            with suppress(FileNotFoundError):
                is_source = (checkout.root / path).samefile(checkout.root / record.path)
        if is_source or is_global(record) or (path is not None and matches_scope(record, path)):
            entries.append(preview)
        if is_source:
            prompt = f"Change the accepted project decision in {record.path}?"
            # Always identify the file at the confirmation boundary, even when the
            # team's text budget is too small for an inline preview.
            question = _bounded(f"{prompt}\n\n{preview}", prompt, budget) or prompt
    if not entries:
        return Guidance(question=question)
    context = _bounded(
        "HandOff project decisions\n\n" + "\n\n".join(entries),
        "Matching project decisions exceed the inline budget. Preview them with handoff ui.",
        budget,
    )
    return Guidance(context=context, question=question)
