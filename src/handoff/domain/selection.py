"""Choose decision guidance and build brief text within a fixed byte limit.

Rules are copied from decision records without rewriting them. Selection uses
declared file paths, or simple word matching when no paths are declared.
No AI model is called, and size is measured in UTF-8 bytes rather than tokens.
"""

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from handoff.domain.decisions import is_global, matches_scope
from handoff.domain.errors import BudgetTooSmall, UnsupportedInput
from handoff.domain.models import (
    DecisionSet,
    DecisionVersion,
    PreparedBrief,
    validate_relative_path,
)

# Saved in receipts to identify these selection rules, independently of package version.
POLICY_VERSION = "scope-extractive-v1"
# Chosen ceiling for complete instruction text, not tokens or a measured optimum.
# Project settings can lower it; config validation and delivery enforce the same ceiling.
HARD_LIMIT = 8000


def _decision_group(record: DecisionVersion) -> str:
    """Format the main rule with its source document, hash, scope and check names.

    protected_text is the rule from the document's Decision section. Supporting
    text from elsewhere in that document is added separately, if space remains.
    """
    return (
        f"\n## {record.id}\n"
        f"Source: {record.path} (SHA-256 {record.document_sha256})\n"
        f"Scopes: {', '.join(record.applies_to)}\n"
        f"Checks: {', '.join(record.checks) if record.checks else 'none declared'}\n\n"
        + record.protected_text
        + "\n"
    )


def _source(record: DecisionVersion, reason: str, kind: str = "protected") -> dict[str, str]:
    """Describe why a rule or its supporting text was included or omitted.

    This dictionary goes into the receipt; it does not add instruction text.
    record.path locates the decision document, not the code file it applies to.
    """
    return {
        "source": record.path,
        "decision_id": record.id,
        "document_sha256": record.document_sha256,
        "kind": kind,
        "reason": reason,
    }


def build_brief(
    description: str,
    paths: Sequence[str],
    decisions: DecisionSet,
    budget: int = HARD_LIMIT,
) -> PreparedBrief:
    """Build instructions and explain the selection, without saving anything.

    Inputs are the task description, declared file paths, captured decisions,
    and the maximum UTF-8 byte size of the complete brief.

    Include global rules and rules matching declared paths. If no paths were
    declared, also consider decisions sharing terms with the task description.
    Word matches are only discovery hints, not proof that a decision applies.
    Add supporting explanations only after the selected rules have been added.

    Return the text, exact decision versions, inclusion/omission reasons and size
    measurements. Invalid inputs raise UnsupportedInput. Required text that is
    too large raises BudgetTooSmall rather than being cut short or dropped.
    RuntimeError means a final check found a mistake in the brief-building code.
    """
    # 1. Require a valid byte limit and a description containing non-whitespace text.
    if type(budget) is not int or not 1 <= budget <= HARD_LIMIT:
        raise UnsupportedInput("The brief budget must be between 1 and 8000 UTF-8 bytes.")
    if not description.strip():
        raise UnsupportedInput("A task description is required.")
    # Remove duplicate paths, sort them for repeatable output, and validate each one.
    scope = sorted(set(paths))
    for path in scope:
        try:
            validate_relative_path(path)
        except ValueError as exc:
            raise UnsupportedInput(str(exc), {"path": path}) from exc
    # 2. Start the Markdown instructions with the task and its declared file paths.
    text = "# HandOff task brief\n\n## Task\n" + description + "\n\n"
    if scope:
        text += "Confirmed paths:\n" + "".join(f"- {path}\n" for path in scope)
    else:
        text += "Scope unknown: applicability is incomplete; confirm project-relative paths.\n"
    text += "\nPrepared guidance records selection, not delivery, understanding or compliance.\n"
    # 3. Separate required decisions from other decisions considered later.
    # The *_groups lists hold receipt explanations, not the instruction text.
    mandatory: list[DecisionVersion] = []
    selected_groups: list[dict[str, str]] = []
    omitted_groups: list[dict[str, str]] = []
    optional_records: list[DecisionVersion] = []
    # Only use accepted decisions that have not been retired by a replacement.
    for record in decisions.effective:
        if is_global(record):
            # An explicit all-project rule is required regardless of declared paths.
            mandatory.append(record)
            selected_groups.append(_source(record, "global guidance"))
        elif any(matches_scope(record, path) for path in scope):
            # A match with any declared path makes this rule required too.
            mandatory.append(record)
            selected_groups.append(_source(record, "matches confirmed scope"))
        else:
            # This is only a candidate list. It does not mean the rule will be added.
            optional_records.append(record)
    # Add each required rule unchanged, with its source information, to the brief.
    text += "".join(_decision_group(record) for record in mandatory)
    if not mandatory:
        text += "\nNo accepted protected decisions match the confirmed scope.\n"
    # Count the task, headings and required rules together. If they do not fit,
    # stop with an error; never silently shorten or drop a required rule.
    required_size = len(text.encode("utf-8"))
    if required_size > budget:
        raise BudgetTooSmall(required_size, budget, [record.id for record in mandatory])
    # Keep a separate list of all included decisions; word matches may add to it.
    included = list(mandatory)
    # 4. Score other decisions by shared terms, only for tasks with unknown scope.
    # Lowercase the description and extract runs of 4+ ASCII letters/digits.
    # Four is a simple filter for short terms, not language-aware word analysis.
    # set() removes repetitions: "customer customer" contributes one term.
    terms = set(re.findall(r"[a-z0-9]{4,}", description.lower()))
    # Each pair holds (shared-term count, decision record).
    ranked: list[tuple[int, DecisionVersion]] = []
    for record in optional_records:
        # Extract unique terms from the decision ID, title and supporting text.
        # This expression does not directly search the protected rule text.
        haystack = set(
            re.findall(
                r"[a-z0-9]{4,}",
                (record.id + " " + record.title + " " + record.optional_text).lower(),
            )
        )
        # & finds terms present in both sets; len() counts the distinct matches.
        # If paths were declared, force a zero score: word matching must not add
        # decisions outside that scope. There is no synonym or meaning analysis.
        rank = len(terms & haystack) if not scope else 0
        ranked.append((rank, record))
    # Consider larger scores first (-3 sorts before -1). For equal scores, sort
    # by decision ID, then source document path, so the order is repeatable.
    for rank, record in sorted(ranked, key=lambda item: (-item[0], item[1].id, item[1].path)):
        if rank:
            # A positive score means at least one term matched. Try adding the
            # complete rule group; candidate is a trial string until accepted.
            candidate = text + _decision_group(record)
            if len(candidate.encode("utf-8")) <= budget:
                # Accept the text and separately record why it was selected.
                text = candidate
                included.append(record)
                selected_groups.append(
                    _source(record, "literal lexical discovery; scope remains unknown")
                )
                # Move to the next decision, skipping the omission code below.
                continue
            reason = "optional protected group does not fit budget"
        else:
            reason = "outside confirmed scope" if scope else "no literal lexical match"
        # Record why this rule was left out; this does not change the brief text.
        omitted_groups.append(_source(record, reason))
    # 5. Rules are now in place. For included decisions only, try adding the rest
    # of their document text (for example, rationale and rejected alternatives).
    # This is existing source text, not the selection reasons saved in the receipt.
    # Try each whole addition in ID order and keep it if it fits. We do not search
    # every possible combination for the best use of the remaining space.
    for record in sorted(included, key=lambda item: item.id):
        if not record.optional_text.strip():
            # There is no supporting text for this decision.
            continue
        candidate = (
            text + f"\n### Supporting material for {record.id}\n" + record.optional_text + "\n"
        )
        if len(candidate.encode("utf-8")) <= budget:
            text = candidate
            selected_groups.append(
                _source(record, "supporting material fits remaining budget", "supporting")
            )
        else:
            # Omit only the supporting text; the decision's main rule stays included.
            omitted_groups.append(
                _source(record, "optional supporting material does not fit budget", "supporting")
            )
    # 6. Check the finished brief directly, independently of the earlier trial
    # additions. Every included rule's exact original wording must still appear.
    for record in included:
        if record.protected_text not in text:
            raise RuntimeError("A protected source slice was changed while rendering the brief.")
    # Check the complete byte size again in case the building logic made a mistake.
    encoded = text.encode("utf-8")
    if len(encoded) > budget:
        raise RuntimeError("The fully rendered brief exceeded its counted budget.")
    # Record actual size, allowed size, selection mode and a fingerprint of the
    # exact final text. These measurements become part of the saved receipt later.
    counters: dict[str, Any] = {
        "utf8_bytes": len(encoded),
        "characters": len(text),
        "limit_utf8_bytes": budget,
        "tokenizer_profile": "none; UTF-8 bytes and Unicode characters only",
        "search_backend": "scope-only" if scope else "literal-lexical",
        "text_sha256": hashlib.sha256(encoded).hexdigest(),
    }
    # 7. Return instructions plus their selection record. prepare_task() will add
    # task/capture IDs and save them. The hashes below identify exact document
    # versions, since a decision can keep its ID while its contents change.
    return PreparedBrief(
        text=text,
        decision_versions=tuple(
            {
                "decision_id": record.id,
                "document_sha256": record.document_sha256,
                "source": record.path,
            }
            for record in included
        ),
        selected_groups=tuple(selected_groups),
        omitted_groups=tuple(omitted_groups),
        counters=counters,
        policy_version=POLICY_VERSION,
    )
