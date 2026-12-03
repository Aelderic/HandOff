"""Expected user-facing failures shared by every application adapter.

Stable codes let interfaces distinguish invalid input and state conflicts from
unexpected programming failures without coupling policy to HTTP or CLI details.
"""

from typing import Any


class HandOffError(Exception):
    """An actionable failure, with a stable machine-readable error code."""

    code = "handoff_error"

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        """Retain a readable explanation and optional structured recovery details."""
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        """Return a shared error payload; adapters choose exit codes or HTTP status."""
        return {"code": self.code, "message": self.message, "details": self.details}


class InvalidDecisionSet(HandOffError):
    """Decision records have invalid metadata, broken links or ambiguous replacements."""

    code = "invalid_decision_set"


class ConfigError(HandOffError):
    """Project or local capture settings cannot be interpreted safely."""

    code = "invalid_configuration"


class WorkspaceChanged(HandOffError):
    """Inputs changed during capture; retry after the working files settle."""

    code = "workspace_changed"


class BudgetTooSmall(HandOffError):
    """Report required UTF-8 bytes and implicated decisions without partial output."""

    code = "budget_too_small"

    def __init__(self, required_size: int, limit: int, decision_ids: list[str]) -> None:
        """Explain overflow without suggesting a limit above the supported ceiling."""
        if decision_ids:
            subject = "The complete brief, including required decision guidance, requires"
            advice = "Narrow the task scope or shorten its description."
        else:
            subject = "The task description, paths and brief framing require"
            advice = "Shorten the description or reduce the path list."
        if limit < 8000:
            advice += " You can also increase the brief budget up to 8,000 UTF-8 bytes."
        super().__init__(
            f"{subject} {required_size} UTF-8 bytes; the brief limit is {limit}. {advice}",
            {"required_size": required_size, "limit": limit, "decision_ids": decision_ids},
        )


class UnsupportedInput(HandOffError):
    """An input or operation lies outside the supported contract."""

    code = "unsupported_input"


class UntrustedCheck(HandOffError):
    """The exact execution definition lacks local approval."""

    code = "untrusted_check"


class ActiveTaskConflict(HandOffError):
    """Starting work would conflict with a task already active in this checkout."""

    code = "active_task_conflict"


class SaveConflict(HandOffError):
    """A retry, ownership check or file write conflicts with existing state."""

    code = "save_conflict"


class StorageUnavailable(HandOffError):
    """Local evidence could not be locked, read, verified or saved."""

    code = "storage_unavailable"


class NotFound(HandOffError):
    """The requested resource is absent from the relevant project or local history."""

    code = "not_found"


class BranchChanged(HandOffError):
    """The current Git branch differs from the task's starting branch."""

    code = "branch_changed"


class CheckConflict(HandOffError):
    """A queued/running verifier conflicts with the requested operation."""

    code = "check_conflict"


class SessionConflict(HandOffError):
    """A different host conversation owns the task; an explicit transfer is needed."""

    code = "session_conflict"
