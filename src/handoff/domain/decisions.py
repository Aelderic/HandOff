"""Determine which decisions remain effective and which file paths they apply to.

These functions use supplied records, without reading files or saving results.
PathSpec supplies Git-style matching; domain.paths shares compiled patterns
between callers without caching project contents or decision collections.
"""

from collections.abc import Collection, Iterable
from typing import Any

from handoff.domain.errors import InvalidDecisionSet
from handoff.domain.models import DecisionSet, DecisionVersion
from handoff.domain.paths import compile_patterns


def matches_scope(decision: DecisionVersion, path: str) -> bool:
    """Return whether one observed path matches this decision's declared scopes.

    The decision must already be validated. Invalid observed path spelling raises
    ValueError rather than being interpreted as a path outside the checkout.
    """
    # Observed Git paths can contain line breaks or backslashes on POSIX. The
    # metadata validator remains stricter; these are filenames, not patterns.
    if (
        not path
        or path.startswith("/")
        or "\x00" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise ValueError("observed paths must be relative POSIX filenames")
    return bool(compile_patterns(decision.applies_to).match_file(path))


def is_global(decision: DecisionVersion) -> bool:
    """Identify the explicit all-project scope, **; other broad patterns are not global."""
    return "**" in decision.applies_to


def resolve_decisions(
    records: Iterable[DecisionVersion], checks: Collection[str] | None = None
) -> DecisionSet:
    """Validate decision relationships and identify guidance available for selection.

    records contains already parsed/validated documents. Return all records for
    history, accepted records not replaced by another decision as effective, and
    non-blocking check-reference findings. Task-path selection happens later.

    Reject duplicate IDs, missing replacement targets, cycles and competing
    non-proposed replacements. A proposed replacement retires nothing; an accepted
    or deprecated replacement retires its predecessors. Never choose by timestamp.

    checks optionally supplies configured check names. None skips that validation;
    an empty collection validates references against no available checks.
    """
    # 1. Sort for repeatable results and build an ID lookup. Distinct documents
    # cannot claim the same ID, even when one is only proposed.
    ordered = tuple(sorted(records, key=lambda record: (record.id, record.path)))
    by_id: dict[str, DecisionVersion] = {}
    for record in ordered:
        if record.id in by_id:
            raise InvalidDecisionSet(
                f"Duplicate decision ID: {record.id}.",
                {"decision_id": record.id, "paths": [by_id[record.id].path, record.path]},
            )
        by_id[record.id] = record
    # 2. Validate every replacement chain, including drafts, before using any rule.
    # supersedes lists older decision IDs; each referenced record must exist.
    for record in ordered:
        for predecessor in record.supersedes:
            if predecessor not in by_id:
                raise InvalidDecisionSet(
                    f"{record.id} replaces missing decision {predecessor}.",
                    {"decision_id": record.id, "missing_target": predecessor},
                )
        # Follow older IDs until the chain ends. Revisiting an ID in THIS walk
        # means a cycle (A replaces B, B replaces A). Start a fresh set per walk:
        # different chains may validly visit the same older record.
        seen: set[str] = set()
        cursor = record.id
        while cursor in by_id:
            if cursor in seen:
                raise InvalidDecisionSet(
                    f"Replacement cycle involving {cursor}.", {"decision_id": cursor}
                )
            seen.add(cursor)
            parents = by_id[cursor].supersedes
            if not parents:
                break
            # Schema 1 permits one predecessor, so each walk follows a chain.
            cursor = parents[0]
    # 3. Track direct replacements separately from the set of all replaced IDs.
    # These are calculated states; the original documents are not modified.
    successors: dict[str, str] = {}
    retired: set[str] = set()
    for record in ordered:
        if record.status == "proposed":
            # A draft replacement must not remove existing accepted guidance.
            continue
        for predecessor in record.supersedes:
            if predecessor in successors:
                # Two non-proposed decisions replacing the same ID are ambiguous.
                raise InvalidDecisionSet(
                    f"Competing replacements for {predecessor} require review.",
                    {
                        "predecessor": predecessor,
                        "successors": [successors[predecessor], record.id],
                    },
                )
            successors[predecessor] = record.id
            cursor = predecessor
            while True:
                # Retire the direct predecessor and every older ID it replaced.
                # A deprecated replacement still prevents old rules reappearing.
                retired.add(cursor)
                parents = by_id[cursor].supersedes
                if not parents:
                    break
                cursor = parents[0]
    # 4. Only accepted, non-replaced records can supply guidance to build_brief().
    effective = tuple(
        record for record in ordered if record.status == "accepted" and record.id not in retired
    )
    effective_ids = {record.id for record in effective}
    findings: list[dict[str, Any]] = []
    if checks is not None:
        # 5. Validate names, without executing tests or judging what they verify.
        # Undefined checks block effective guidance; inactive records get findings.
        for record in ordered:
            # Set difference finds declared names absent from the shared config.
            missing = sorted(set(record.checks) - set(checks))
            if not missing:
                continue
            details = {"decision_id": record.id, "path": record.path, "checks": missing}
            if record.id in effective_ids:
                raise InvalidDecisionSet(
                    f"Effective decision {record.id} references undefined checks: {', '.join(missing)}.",
                    details,
                )
            findings.append({"kind": "unresolved_check", **details})
    # Preserve all history alongside the usable subset and non-blocking findings.
    return DecisionSet(records=ordered, effective=effective, findings=tuple(findings))


def effective_state(record: DecisionVersion, decisions: DecisionSet) -> str:
    """Label a record for display; superseded is calculated, not a document status."""
    if record.status == "proposed":
        return "proposed"
    if record.status == "deprecated":
        return "deprecated"
    return "accepted" if record.id in {item.id for item in decisions.effective} else "superseded"
