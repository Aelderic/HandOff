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
from handoff.infrastructure.git import Checkout, register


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
    for item in inputs:
        validate_relative_path(item)
    if checkout is None:
        checkout = register(root)
    base = root.resolve().relative_to(checkout.root)
    paths = {(base / item).as_posix() for item in inputs}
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
    source_paths: list[str] = []
    source_previews: list[str] = []
    for record in decisions.effective:
        source = f"{record.title} ({record.path})"
        preview = f"{source}\n{record.protected_text}"
        is_source = _edits_source(checkout.root, record.path, paths)
        if is_source or is_global(record) or any(matches_scope(record, item) for item in paths):
            entries.append(preview)
        if is_source:
            source_paths.append(record.path)
            source_previews.append(preview)
    question = ""
    if source_paths:
        subject = "decision" if len(source_paths) == 1 else "decisions"
        prompt = f"Change the accepted project {subject} in {', '.join(source_paths)}?"
        question = _bounded("\n\n".join([prompt, *source_previews]), prompt, budget)
        if not question:
            # Preserve a usable confirmation when the inline budget cannot fit the paths.
            question = (
                prompt
                if len(source_paths) == 1
                else f"Change {len(source_paths)} accepted project decisions? Preview in handoff ui."
            )
    if not entries:
        return Guidance(question=question)
    context = _bounded(
        "HandOff project decisions\n\n" + "\n\n".join(entries),
        "Matching project decisions exceed the inline budget. Preview them with handoff ui.",
        budget,
    )
    return Guidance(context=context, question=question)
