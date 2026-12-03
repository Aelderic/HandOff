"""Check database constraints, transaction rollback, migrations and process ownership.

Direct SQL intentionally bypasses application guards to exercise storage itself.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import handoff.infrastructure.database as database_module
from handoff.domain.errors import StorageUnavailable
from handoff.infrastructure.database import Database


def seed(db: Database) -> None:
    """Insert linked records directly so tests can isolate database constraints and rollback."""
    with db.connect() as con:
        con.execute("INSERT INTO snapshots VALUES (?, ?, ?)", ("snapshot", "project", "{}"))
        con.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("task", "active", "task text", "snapshot", "request", "hash", "{}"),
        )
        con.execute("INSERT INTO decision_versions VALUES (?, ?, ?)", ("rule", "sha", "{}"))
        con.execute(
            "INSERT INTO current_decisions VALUES (?, ?, ?)", ("rule", "sha", "generation-1")
        )
        con.execute(
            "INSERT INTO briefs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("brief", "task", "snapshot", 1, 1, "exact text", "text-sha", "{}"),
        )
        con.execute("INSERT INTO brief_decisions VALUES (?, ?, ?)", ("brief", "rule", "sha"))


def test_migration_and_every_connection_enables_foreign_keys(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    for _ in range(2):
        with db.connect() as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == 1
            assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    with pytest.raises(StorageUnavailable), db.connect() as con:
        con.execute(
            "INSERT INTO brief_decisions VALUES (?, ?, ?)", ("missing-brief", "missing-rule", "sha")
        )
    reopened = Database(tmp_path / "state")
    assert reopened.rows("SELECT * FROM brief_decisions") == []


def test_reindex_does_not_delete_retained_history_and_rollback_is_atomic(tmp_path: Path) -> None:
    # Replace only the current index pointers, then force a transaction failure.
    # Historical versions and exact brief links must survive both operations.
    db = Database(tmp_path / "state")
    seed(db)
    with db.connect() as con:
        con.execute("DELETE FROM current_decisions")
        con.execute("INSERT INTO decision_versions VALUES (?, ?, ?)", ("rule", "new-sha", "{}"))
        con.execute(
            "INSERT INTO current_decisions VALUES (?, ?, ?)", ("rule", "new-sha", "generation-2")
        )
    assert len(db.rows("SELECT * FROM decision_versions")) == 2
    assert db.rows("SELECT document_sha256 FROM brief_decisions") == [{"document_sha256": "sha"}]
    assert db.rows("SELECT text FROM briefs") == [{"text": "exact text"}]
    with pytest.raises(RuntimeError), db.connect() as con:
        con.execute("DELETE FROM current_decisions")
        raise RuntimeError("abort this transaction")
    assert db.rows("SELECT generation FROM current_decisions") == [{"generation": "generation-2"}]


def test_one_active_task_and_one_pending_check_are_database_invariants(tmp_path: Path) -> None:
    # These direct inserts bypass application guards to verify the SQL constraints
    # still reject conflicting active work.
    db = Database(tmp_path / "state")
    seed(db)
    with pytest.raises(StorageUnavailable), db.connect() as con:
        con.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("other", "active", "task", "snapshot", "r2", "h", "{}"),
        )
    row = ("run", "task", "check", "queued", None, "snapshot", "fingerprint", "r", "h", "{}")
    with db.connect() as con:
        con.execute("INSERT INTO check_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    with pytest.raises(StorageUnavailable), db.connect() as con:
        con.execute(
            "INSERT INTO check_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ("other-run", *row[1:])
        )
    with db.connect() as con:
        con.execute(
            "UPDATE check_runs SET lifecycle='finished', verdict='passed' WHERE run_id='run'"
        )
        con.execute(
            "INSERT INTO check_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ("other-run", *row[1:])
        )
    assert len(db.rows("SELECT * FROM check_runs")) == 2


def test_failed_migration_does_not_publish_partial_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenMigration:
        def joinpath(self, _: str) -> BrokenMigration:
            return self

        def read_text(self) -> str:
            return "CREATE TABLE half_migrated (id TEXT); INVALID SQL;"

    monkeypatch.setattr(database_module, "files", lambda _: BrokenMigration())
    location = tmp_path / "broken"
    with pytest.raises(StorageUnavailable, match="migration failed"):
        Database(location)
    with sqlite3.connect(location / "state.sqlite3") as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        assert con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_lock_timeout_is_explicit(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    seed(db)
    with (
        db.lock(),
        pytest.raises(StorageUnavailable, match="holds this checkout"),
        db.lock(timeout=0.01),
    ):
        pytest.fail("second writer unexpectedly acquired the same checkout lock")


def test_owner_lease_is_shared_across_instances_and_survives_garbage_collection(
    tmp_path: Path,
) -> None:
    # Ownership belongs to the live process, not a particular Database instance
    # or the continued existence of a stale lock filename.
    import gc

    state = tmp_path / "state"
    first = Database(state)
    lease = first.owner_lease()
    assert Database(state).owner_lease() == lease
    del first
    gc.collect()
    assert Database(state).owner_alive(lease)
    assert not Database(state).owner_alive("0" * 32 + ".lock")
    stale = state / "owned" / ("1" * 32 + ".lock")
    stale.write_text("unowned stale file")
    assert not Database(state).owner_alive(stale.name)


@pytest.mark.parametrize(
    "name",
    [
        "../escape.lock",
        "/tmp/escape.lock",
        "owned/" + "a" * 32 + ".lock",
        "a.lock",
        "A" * 32 + ".lock",
        None,
    ],
)
def test_owner_lease_rejects_invalid_filenames(tmp_path: Path, name: str) -> None:
    with pytest.raises(StorageUnavailable, match="Invalid process owner lease"):
        Database(tmp_path / "state").owner_alive(name)


def test_owner_lease_rejects_symlink_file_and_parent(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    lease = db.owner_lease()
    target = tmp_path / "outside"
    target.write_text("outside")
    alias = db.directory / "owned" / ("2" * 32 + ".lock")
    alias.symlink_to(target)
    with pytest.raises(StorageUnavailable, match="regular file"):
        db.owner_alive(alias.name)
    (db.directory / "owned").rename(db.directory / "previous-owned")
    (db.directory / "owned").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(StorageUnavailable, match="symlink"):
        db.owner_alive(lease)
    with pytest.raises(StorageUnavailable, match="symlink"):
        db.owner_lease()


def test_process_exit_releases_owner_lease_even_if_pid_would_appear_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import selectors
    import subprocess
    import sys

    state = tmp_path / "state"
    db = Database(state)
    code = """
import gc, json, os, sys
from pathlib import Path
from handoff.infrastructure.database import Database
owner = Database(Path(sys.argv[1]))
lease = owner.owner_lease()
del owner
gc.collect()
print(json.dumps({'lease': lease, 'pid': os.getpid()}), flush=True)
sys.stdin.read(1)
"""
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", code, str(state)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None and process.stdin is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=10), "Lease child did not finish startup"
        message = json.loads(process.stdout.readline())
        assert db.owner_alive(message["lease"])
        process.stdin.write("x")
        process.stdin.flush()
        assert process.wait(timeout=10) == 0
        # A recycled PID or successful signal-zero probe cannot keep this unique
        # lock owned. The lease API never asks whether that PID exists.
        monkeypatch.setattr(database_module.os, "kill", lambda *_: None)
        assert not db.owner_alive(message["lease"])
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream:
                stream.close()
