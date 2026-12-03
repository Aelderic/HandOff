"""Find changed files, guidance gaps, and changes to decision documents.

Work from supplied snapshots, decisions and brief receipts; do not read files or
save results here. Guidance coverage records which exact decision versions were
included in instructions. It does not establish delivery or correct code behavior.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from handoff.domain.decisions import matches_scope
from handoff.domain.models import DecisionSet, DecisionVersion


def changed_paths(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """Compare starting and current snapshot inventories; return changed file paths.

    A path changes when its content hash, byte size or executable flag differs,
    or when it appears on only one side. Git commits and staging do not affect
    this comparison. A rename is reported as the old and new paths, not paired.

    Skip paths explicitly marked unobserved in the current capture: we cannot
    tell whether they changed or were deleted. No live files are read.
    """
    # Keep separate lookups for each snapshot: path -> (hash, size, executable).
    # The same path can have different information in before and after.
    before = {
        entry["path"]: (entry["sha256"], entry["size"], entry["executable"])
        for entry in baseline["files"]
    }
    after = {
        entry["path"]: (entry["sha256"], entry["size"], entry["executable"])
        for entry in current["files"]
    }
    # Capture may now exclude a previously captured path. Missing from this
    # inventory then means "not inspected", not "deleted". Accept either a path
    # string or a dictionary containing a path; an absent list means no such paths.
    unobserved = {
        item if isinstance(item, str) else item.get("path")
        for item in current.get("unobserved", [])
    }
    # | combines filenames from both snapshots, keeping each name once. It does
    # not combine their file information. Considering both sides catches new
    # files as well as removed ones. For each name, compare the separate tuples;
    # .get() returns None if the path is absent. Return only differing, observed
    # paths, sorted for repeatable output.
    return sorted(
        path
        for path in before.keys() | after.keys()
        if path not in unobserved and before.get(path) != after.get(path)
    )


def _keys(versions: Iterable[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """Turn receipt entries into unique (decision ID, document hash) pairs.

    The hash distinguishes document versions that share the same decision ID.
    Receipt order and repeated entries do not affect membership checks.
    """
    return {(item["decision_id"], item["document_sha256"]) for item in versions}


def _finding(record: DecisionVersion, path: str) -> dict[str, str]:
    """Identify the missing decision version and the changed file it applies to.

    source is the decision document's path; path is the changed project file.
    """
    return {
        "decision_id": record.id,
        "document_sha256": record.document_sha256,
        "source": record.path,
        "path": path,
    }


def review_coverage(
    paths: Sequence[str],
    baseline_decisions: DecisionSet,
    current_decisions: DecisionSet,
    initial_versions: Iterable[Mapping[str, Any]],
    context_versions: Iterable[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Report missing guidance and decision-document changes for a task review.

    paths contains actual changed files, not just the task's declared scope.
    baseline_decisions comes from task start; current_decisions comes from review.
    The caller supplies initial_versions from the FIRST brief's receipt and
    context_versions from ALL briefs in the current working-context generation.

    Check starting decisions against the first brief, and current decisions
    against current-context guidance. A later brief can cover a current need
    while leaving the original omission recorded. Membership requires the exact
    decision ID and document hash, not just similar wording or the same ID.

    Separately report added, removed, edited or moved decision documents.
    Return findings only; do not execute checks, save results, or judge whether
    the changed code follows the rules.
    """
    # Convert receipt entries to sets so exact versions are easy to look up.
    initial = _keys(initial_versions)
    context = _keys(context_versions)
    result: dict[str, list[dict[str, Any]]] = {
        "missing_initial_guidance": [],
        "current_guidance_missing": [],
        "policy_changed": [],
    }
    # 1. For every actual changed path, ask: did an applicable starting decision
    # version fail to appear in the FIRST brief? Later briefs cannot change this.
    for record in baseline_decisions.effective:
        for path in sorted(set(paths)):
            if matches_scope(record, path) and record.version_key not in initial:
                result["missing_initial_guidance"].append(_finding(record, path))
    # 2. Ask the current question separately: is an applicable current decision
    # version absent from ALL briefs in this context generation? A supplemental
    # brief can satisfy this check even when the first-brief gap above remains.
    for record in current_decisions.effective:
        for path in sorted(set(paths)):
            if matches_scope(record, path) and record.version_key not in context:
                result["current_guidance_missing"].append(_finding(record, path))
    # 3. Compare decision documents themselves, independently of brief inclusion
    # or source-file changes. Use all records, including proposed/retired ones.
    before = {record.id: record for record in baseline_decisions.records}
    after = {record.id: record for record in current_decisions.records}
    # Visit each ID found on either side once. Keep the old/new records separate;
    # .get() returns None when a decision is absent from that collection.
    for decision_id in sorted(before.keys() | after.keys()):
        old = before.get(decision_id)
        new = after.get(decision_id)
        if old is None:
            # This ID exists now but did not exist at task start.
            result["policy_changed"].append(
                {
                    "decision_id": decision_id,
                    "change": "document_added",
                    "source": new.path if new else "",
                }
            )
        elif new is None:
            # This ID existed at task start but is now absent.
            result["policy_changed"].append(
                {"decision_id": decision_id, "change": "document_removed", "source": old.path}
            )
        # Both records exist. Report changed bytes or a changed source location.
        # Even formatting/rationale edits change the full-document hash; this
        # comparison does not decide whether the rule's meaning changed.
        elif old.document_sha256 != new.document_sha256 or old.path != new.path:
            result["policy_changed"].append(
                {
                    "decision_id": decision_id,
                    "change": "document_changed",
                    "source": new.path,
                    "baseline_sha256": old.document_sha256,
                    "current_sha256": new.document_sha256,
                }
            )
    # Empty lists mean no findings in those categories, not proof of code correctness.
    return result
