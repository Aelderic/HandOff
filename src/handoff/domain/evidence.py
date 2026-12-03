"""Compare saved check inputs with current inputs without changing test verdicts."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

Freshness = Literal["matches_recorded_inputs", "historical", "unknown"]


def evidence_freshness(
    run: Mapping[str, Any],
    current_snapshot: Mapping[str, Any] | None,
    current_decision_versions: Sequence[Mapping[str, str]] | None,
    current_execution_fingerprint: str | None,
) -> Freshness:
    """Compare a saved run's inputs with current observations; return freshness.

    Return "unknown" for incomplete observations, "matches_recorded_inputs" when
    snapshot, decision versions and execution setup match, or "historical" when
    any differs. None means unavailable; an empty decision list is valid.

    Do not run tests or modify inputs. Freshness describes input identity, not
    behavior or success: a passing or failing verdict remains unchanged.
    """
    # A brief_inputs capture can omit source files used by the check.
    if current_snapshot is None or current_snapshot.get("kind") != "project":
        return "unknown"
    # Any explicitly unobserved path prevents a full match. This is conservative:
    # we do not analyze whether that path affects the test. Routine exclusions
    # such as .git are not automatically listed as unobserved.
    if (
        current_snapshot.get("unobserved")
        or current_decision_versions is None
        or current_execution_fingerprint is None
    ):
        return "unknown"
    # Require both snapshot identity and recorded decision-version information.
    snapshot_id = current_snapshot.get("snapshot_id")
    if snapshot_id is None:
        return "unknown"
    recorded_versions = run.get("decision_versions")
    if recorded_versions is None:
        return "unknown"

    def keys(versions: Sequence[Mapping[str, str]]) -> set[tuple[str, str]]:
        """Compare unique (decision ID, document hash) pairs, ignoring list order."""
        return {(item["decision_id"], item["document_sha256"]) for item in versions}

    # Execution identity includes the recipe, runtime, helper and environment.
    if (
        run.get("snapshot_id") == snapshot_id
        and keys(recorded_versions) == keys(current_decision_versions)
        and run.get("execution_fingerprint") == current_execution_fingerprint
    ):
        return "matches_recorded_inputs"
    # Even a comment-only edit can change input identity without changing behavior.
    return "historical"
