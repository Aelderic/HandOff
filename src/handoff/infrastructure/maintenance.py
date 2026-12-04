"""Clean temporary run copies separately from explicitly deleting saved history.

Maintenance never edits a registered repository. It holds the checkout's local
lock through cleanup so another HandOff operation cannot save references to
objects being removed. Filesystem cleanup is reported separately from database
deletion because the two cannot be rolled back as one transaction.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

from handoff.domain.errors import (
    ActiveTaskConflict,
    CheckConflict,
    HandOffError,
    UnsupportedInput,
)
from handoff.infrastructure.common import canonical, is_link
from handoff.infrastructure.database import Database

# These are application-owned names, never SQL identifiers supplied by a user.
COUNT_QUERIES = {
    "deliveries": "SELECT count(*) FROM deliveries",
    "brief_decisions": "SELECT count(*) FROM brief_decisions",
    "briefs": "SELECT count(*) FROM briefs",
    "check_runs": "SELECT count(*) FROM check_runs",
    "observations": "SELECT count(*) FROM observations",
    "tasks": "SELECT count(*) FROM tasks",
    "current_decisions": "SELECT count(*) FROM current_decisions",
    "decision_versions": "SELECT count(*) FROM decision_versions",
    "snapshots": "SELECT count(*) FROM snapshots",
    "proposals": "SELECT count(*) FROM proposals",
    "requests": "SELECT count(*) FROM requests",
    "local_trust": "SELECT count(*) FROM local_trust",
}
# Delete dependent rows before their referenced records. Trust and settings are
# deliberately absent: removing history does not revoke local execution approval.
DELETE_HISTORY = (
    "DELETE FROM deliveries",
    "DELETE FROM brief_decisions",
    "DELETE FROM briefs",
    "DELETE FROM check_runs",
    "DELETE FROM observations",
    "DELETE FROM tasks",
    "DELETE FROM current_decisions",
    "DELETE FROM decision_versions",
    "DELETE FROM snapshots",
    "DELETE FROM proposals",
    "DELETE FROM requests",
)
# Disposable subdirectories within a terminal run; output logs/results stay behind.
CACHE_NAMES = ("project", "venv", "home", "tmp")
# Entire artifact trees removed only by explicit history deletion, after SQL commits.
ARTIFACT_NAMES = ("objects", "runs", "logs")


def _root(db: Database) -> Path:
    """Confirm maintenance is operating on this database's real local state directory."""
    try:
        directory = Path(db.directory).absolute()
        if is_link(directory) or is_link(db.path):
            raise UnsupportedInput(
                "Maintenance requires a regular local state directory and database."
            )
        root = directory.resolve(strict=True)
        if not root.is_dir() or db.path.resolve(strict=True).parent != root:
            raise UnsupportedInput("The database does not belong to this local state directory.")
        return root
    except OSError as exc:
        raise UnsupportedInput("The local state directory could not be inspected safely.") from exc


def _directory(root: Path, relative: Path) -> Path:
    """Validate every parent before touching a named state subtree.

    Internal symlinks in a venv are safe for shutil.rmtree: they are unlinked,
    never followed. A linked subtree root or parent is refused instead.
    """
    if relative.is_absolute() or any(part in {"..", "."} for part in relative.parts):
        raise UnsupportedInput("A maintenance target escaped the local state directory.")
    candidate = root
    for part in relative.parts:
        candidate = candidate / part
        try:
            mode = candidate.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UnsupportedInput(
                "A maintenance directory could not be inspected safely.",
                {"path": relative.as_posix()},
            ) from exc
        if is_link(candidate) or not stat.S_ISDIR(mode):
            raise UnsupportedInput(
                "A maintenance directory was replaced by a link or non-directory; no linked target was followed.",
                {"path": relative.as_posix()},
            )
    return candidate


def _counts(connection: sqlite3.Connection) -> dict[str, int]:
    """Count only the fixed, application-owned history tables listed above."""
    return {name: int(connection.execute(sql).fetchone()[0]) for name, sql in COUNT_QUERIES.items()}


def history_stats(db: Database) -> dict[str, Any]:
    """Return record counts without inspecting source content or running checks."""
    with db.lock(), db.connect() as connection:
        root = _root(db)
        return {
            "state_dir": str(root),
            "tables": _counts(connection),
            "active_tasks": int(
                connection.execute("SELECT count(*) FROM tasks WHERE state='active'").fetchone()[0]
            ),
            "pending_checks": int(
                connection.execute(
                    "SELECT count(*) FROM check_runs WHERE lifecycle IN ('queued','running')"
                ).fetchone()[0]
            ),
        }


def _remove(root: Path, relative: Path) -> bool:
    """Remove a validated state subtree, returning False when it is already absent."""
    target = _directory(root, relative)
    if not target.exists():
        return False
    # CPython's fd-based implementation on the supported POSIX platforms checks
    # directory identities and does not traverse symlinks contained in a tree.
    if sys.platform == "win32":
        from handoff.infrastructure.windows_cleanup import remove_tree

        remove_tree(root, relative)
        return True
    if not shutil.rmtree.avoids_symlink_attacks:
        raise UnsupportedInput("Safe directory removal is unavailable on this platform.")
    shutil.rmtree(target)
    return True


def clear_caches(db: Database) -> dict[str, Any]:
    """Remove disposable copies for finished/interrupted runs; keep saved evidence.

    Objects, logs, run records and pending execution directories remain intact.
    Validate every target before starting removal, then report cleanup failures.
    """
    with db.lock():
        root = _root(db)
        terminal = db.rows(
            "SELECT run_id FROM check_runs WHERE lifecycle IN ('finished','interrupted') ORDER BY run_id"
        )
        targets: list[Path] = []
        for run in terminal:
            run_id = run["run_id"]
            if not isinstance(run_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", run_id
            ):
                raise UnsupportedInput(
                    "A stored verifier run ID is not a safe local directory name."
                )
            for name in CACHE_NAMES:
                relative = Path("runs") / run_id / name
                _directory(root, relative)
                targets.append(relative)
        removed: list[str] = []
        errors: list[dict[str, str]] = []
        for relative in targets:
            try:
                if _remove(root, relative):
                    removed.append(relative.as_posix())
            except (OSError, UnsupportedInput) as exc:
                errors.append({"path": relative.as_posix(), "error": type(exc).__name__})
        return {
            "removed": removed,
            "cleanup_complete": not errors,
            "cleanup_errors": errors,
            "history_preserved": True,
            "objects_preserved": True,
            "logs_preserved": True,
            "pending_runs_preserved": True,
        }


def delete_history(db: Database, confirmed: bool) -> dict[str, Any]:
    """Explicitly remove personal history after all tasks and checks stop.

    Database deletion commits before unreferenced artifacts are removed. A
    cleanup failure is reported separately because it cannot undo that commit.
    Shared documents, trust, settings and integration metadata are preserved.
    """
    if not confirmed:
        raise HandOffError("Deleting personal history requires the explicit --confirm option.")
    with db.lock():
        root = _root(db)
        for name in ARTIFACT_NAMES:
            _directory(root, Path(name))
        with db.connect() as connection:
            # Block new SQLite writers while checking that no active task/run can
            # still need this history. The outer application lock covers cleanup too.
            connection.execute("BEGIN IMMEDIATE")
            active = connection.execute("SELECT task_id FROM tasks WHERE state='active'").fetchone()
            if active:
                raise ActiveTaskConflict(
                    "Close the active task before deleting personal history.",
                    {"task_id": active["task_id"]},
                )
            pending = connection.execute(
                "SELECT run_id FROM check_runs WHERE lifecycle IN ('queued','running')"
            ).fetchone()
            if pending:
                raise CheckConflict(
                    "Stop the queued or running check before deleting personal history.",
                    {"run_id": pending["run_id"]},
                )
            before = _counts(connection)
            for statement in DELETE_HISTORY:
                connection.execute(statement)
            # Older local histories may retain optional search tables with copied source text.
            fts = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_search'"
            ).fetchone()
            if fts:
                connection.execute("DELETE FROM decision_search")
            connection.execute(
                "INSERT OR REPLACE INTO settings(key,payload) VALUES('index_status',?)",
                (
                    canonical(
                        {"schema_version": 1, "valid": False, "reason": "personal_history_deleted"}
                    ),
                ),
            )
        # Database deletion has committed. Later file-removal errors cannot undo it;
        # report them so callers can distinguish deleted history from incomplete cleanup.
        removed: list[str] = []
        errors: list[dict[str, str]] = []
        for name in ARTIFACT_NAMES:
            try:
                if _remove(root, Path(name)):
                    removed.append(name)
            except (OSError, UnsupportedInput) as exc:
                errors.append({"path": name, "error": type(exc).__name__})
        try:
            _directory(root, Path("objects")).mkdir(exist_ok=True, mode=0o700)
        except (OSError, UnsupportedInput) as exc:
            errors.append({"path": "objects", "error": type(exc).__name__})
        return {
            "history_deleted": True,
            "deleted_records": {
                name: count for name, count in before.items() if name != "local_trust"
            },
            "removed_artifacts": removed,
            "cleanup_complete": not errors,
            "cleanup_errors": errors,
            "trust_and_settings_preserved": True,
            "shared_files_preserved": True,
        }
