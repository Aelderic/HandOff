"""Check which local files and records cache clearing or history deletion may remove.

Build linked history and run artifacts, then exercise both normal cleanup and
failures. Shared project files, trust and retained evidence have separate rules.
"""

import json
import sys
from pathlib import Path

import pytest

import handoff.infrastructure.maintenance as maintenance
from handoff.domain.errors import (
    ActiveTaskConflict,
    CheckConflict,
    HandOffError,
    StorageUnavailable,
    UnsupportedInput,
)
from handoff.infrastructure.database import Database
from handoff.infrastructure.maintenance import clear_caches, delete_history, history_stats


def seed(db: Database, *, task_state: str = "closed", lifecycle: str = "finished") -> None:
    """Create linked history, local settings and on-disk evidence to test retention boundaries."""
    with db.connect() as connection:
        connection.execute("INSERT INTO snapshots VALUES ('snapshot','project','{}')")
        connection.execute("INSERT INTO decision_versions VALUES ('rule','sha','{}')")
        connection.execute("INSERT INTO current_decisions VALUES ('rule','sha','generation')")
        connection.execute(
            "INSERT INTO tasks VALUES ('task',?,'Task','snapshot','start-request','hash','{}')",
            (task_state,),
        )
        connection.execute(
            "INSERT INTO briefs VALUES ('brief','task','snapshot',1,1,'exact brief','text-sha','{}')"
        )
        connection.execute("INSERT INTO brief_decisions VALUES ('brief','rule','sha')")
        connection.execute(
            "INSERT INTO deliveries VALUES ('delivery','brief','exported','text-sha','now')"
        )
        connection.execute(
            "INSERT INTO observations VALUES ('observation','task',1,'tool-use','{}')"
        )
        connection.execute(
            "INSERT INTO check_runs VALUES ('run_finished','task','check',?,'passed','snapshot','execution','check-request','hash','{}')",
            (lifecycle,),
        )
        connection.execute(
            "INSERT INTO proposals(proposal_id,status,candidate_sha256,payload) VALUES ('proposal','draft','candidate','{}')"
        )
        connection.execute(
            "INSERT INTO requests VALUES ('start_task','start-request','hash','task')"
        )
        connection.execute(
            "INSERT INTO local_trust VALUES ('check','execution','{\"approved\":true}')"
        )
        connection.execute(
            "INSERT INTO settings VALUES ('checkout_identity','{\"identity\":\"checkout\"}')"
        )
        connection.execute(
            "INSERT INTO settings VALUES ('capture-policy','{\"exclude_patterns\":[\".env\"]}')"
        )
        connection.execute("INSERT INTO settings VALUES ('index_status','{\"valid\":true}')")
        # Clear derived search data left by earlier local preview versions too.
        connection.execute("CREATE TABLE decision_search (decision_id TEXT, text TEXT)")
        connection.execute("INSERT INTO decision_search VALUES ('rule','Exact protected wording')")
    (db.directory / "objects/ab").mkdir(parents=True)
    (db.directory / "objects/ab/object").write_bytes(b"immutable captured bytes")
    (db.directory / "logs").mkdir()
    (db.directory / "logs/diagnostic.log").write_text("bounded diagnostic")
    (db.directory / "integration-install.json").write_text('{"owned":[]}')
    materialize(db.directory / "runs/run_finished")


def materialize(run: Path) -> None:
    """Create disposable run copies alongside files that must remain as execution evidence."""
    for name in ("project", "venv", "home", "tmp"):
        (run / name).mkdir(parents=True)
        (run / name / "copy").write_text("dispensable copy")
    for name in ("output.log", "result.json", "recipe.json", "check_helper.py"):
        (run / name).write_text("retained execution evidence")


def test_clear_caches_preserves_records_objects_logs_and_pending_or_unknown_runs(
    tmp_path: Path,
) -> None:
    # Delete only disposable copies for terminal runs. Preserve evidence and avoid
    # paths whose ownership or execution state makes removal unsafe.
    db = Database(tmp_path / "state")
    seed(db)
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO check_runs VALUES ('run_interrupted','task','check','interrupted','execution_error','snapshot','execution','r2','hash','{}')"
        )
        connection.execute(
            "INSERT INTO check_runs VALUES ('run_pending','task','check','queued',NULL,'snapshot','execution','r3','hash','{}')"
        )
    materialize(db.directory / "runs/run_interrupted")
    materialize(db.directory / "runs/run_pending")
    materialize(db.directory / "runs/unknown_directory")
    external = tmp_path / "external_interpreter"
    external.write_text("never remove the original interpreter")
    (db.directory / "runs/run_finished/venv/python").symlink_to(external)
    before = history_stats(db)
    result = clear_caches(db)
    assert result["cleanup_complete"]
    assert len(result["removed"]) == 8
    assert history_stats(db) == before
    for run in ("run_finished", "run_interrupted"):
        assert not (db.directory / f"runs/{run}/project").exists()
        assert (
            db.directory / f"runs/{run}/output.log"
        ).read_text() == "retained execution evidence"
        assert (db.directory / f"runs/{run}/result.json").exists()
        assert (db.directory / f"runs/{run}/recipe.json").exists()
        assert (db.directory / f"runs/{run}/check_helper.py").exists()
    assert (db.directory / "runs/run_pending/project/copy").exists()
    assert (db.directory / "runs/unknown_directory/project/copy").exists()
    assert (db.directory / "objects/ab/object").read_bytes() == b"immutable captured bytes"
    assert (db.directory / "logs/diagnostic.log").exists()
    assert external.read_text() == "never remove the original interpreter"
    assert clear_caches(db)["removed"] == []


def test_history_deletion_requires_confirmation_and_idle_work(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    seed(db, task_state="active")
    with pytest.raises(HandOffError, match="--confirm"):
        delete_history(db, confirmed=False)
    with pytest.raises(ActiveTaskConflict):
        delete_history(db, confirmed=True)
    with db.connect() as connection:
        connection.execute("UPDATE tasks SET state='closed'")
        connection.execute("UPDATE check_runs SET lifecycle='running'")
    with pytest.raises(CheckConflict):
        delete_history(db, confirmed=True)
    assert history_stats(db)["tables"]["briefs"] == 1
    assert (db.directory / "objects/ab/object").exists()


def test_delete_history_commits_foreign_keys_and_preserves_trust_settings_and_shared_files(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "state")
    seed(db)
    shared = tmp_path / "checkout/docs/decisions/rule.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("shared reviewed document")
    trust = db.rows("SELECT * FROM local_trust")
    settings = db.rows("SELECT * FROM settings WHERE key!='index_status' ORDER BY key")
    result = delete_history(db, confirmed=True)
    assert result["history_deleted"] and result["cleanup_complete"]
    assert all(count == 1 for count in result["deleted_records"].values())
    stats = history_stats(db)
    assert all(count == 0 for name, count in stats["tables"].items() if name != "local_trust")
    assert stats["tables"]["local_trust"] == 1
    assert db.rows("SELECT * FROM local_trust") == trust
    assert db.rows("SELECT * FROM settings WHERE key!='index_status' ORDER BY key") == settings
    assert (
        json.loads(db.rows("SELECT payload FROM settings WHERE key='index_status'")[0]["payload"])[
            "valid"
        ]
        is False
    )
    assert db.rows("SELECT * FROM decision_search") == []
    assert (db.directory / "objects").is_dir()
    assert list((db.directory / "objects").iterdir()) == []
    assert not (db.directory / "runs").exists()
    assert not (db.directory / "logs").exists()
    assert (db.directory / "integration-install.json").read_text() == '{"owned":[]}'
    assert shared.read_text() == "shared reviewed document"
    assert Database(db.directory).rows("PRAGMA user_version")[0]["user_version"] == 1
    assert delete_history(db, confirmed=True)["cleanup_complete"]


def test_sql_failure_rolls_back_records_before_any_artifact_cleanup(tmp_path: Path) -> None:
    # The trigger forces rollback. No captured bytes or run files may be removed
    # until history deletion has successfully committed.
    db = Database(tmp_path / "state")
    seed(db)
    with db.connect() as connection:
        connection.execute(
            "CREATE TRIGGER stop_deletion BEFORE DELETE ON briefs BEGIN SELECT RAISE(ABORT,'forced rollback'); END"
        )
    before = history_stats(db)
    with pytest.raises(StorageUnavailable):
        delete_history(db, confirmed=True)
    assert history_stats(db) == before
    assert (db.directory / "objects/ab/object").exists()
    assert (db.directory / "runs/run_finished/project/copy").exists()
    assert (
        json.loads(db.rows("SELECT payload FROM settings WHERE key='index_status'")[0]["payload"])[
            "valid"
        ]
        is True
    )


@pytest.mark.parametrize("operation", [clear_caches, lambda db: delete_history(db, confirmed=True)])
def test_linked_parent_is_refused_without_following_its_target(
    tmp_path: Path, operation: object
) -> None:
    db = Database(tmp_path / "state")
    seed(db)
    (db.directory / "runs").rename(db.directory / "saved-runs")
    external = tmp_path / "external"
    materialize(external / "run_finished")
    (db.directory / "runs").symlink_to(external, target_is_directory=True)
    with pytest.raises(UnsupportedInput):
        operation(db)  # type: ignore[operator]
    assert (external / "run_finished/project/copy").read_text() == "dispensable copy"
    assert history_stats(db)["tables"]["briefs"] == 1


def test_linked_cache_root_is_refused_before_removing_other_caches(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    seed(db)
    project = db.directory / "runs/run_finished/project"
    project.rename(project.with_name("preserved_project"))
    external = tmp_path / "external"
    external.mkdir()
    (external / "important").write_text("must survive")
    project.symlink_to(external, target_is_directory=True)
    with pytest.raises(UnsupportedInput):
        clear_caches(db)
    assert (external / "important").read_text() == "must survive"
    assert (db.directory / "runs/run_finished/venv/copy").exists()


def test_corrupt_run_path_cannot_escape_the_cache_boundary(tmp_path: Path) -> None:
    db = Database(tmp_path / "state")
    seed(db)
    with db.connect() as connection:
        connection.execute("UPDATE check_runs SET run_id='../outside'")
    with pytest.raises(UnsupportedInput):
        clear_caches(db)
    assert (db.directory / "runs/run_finished/project/copy").exists()


def test_cleanup_failure_reports_committed_history_deletion_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Filesystem cleanup can fail after SQLite commits; report partial cleanup
    # honestly and permit another cleanup attempt without restoring deleted history.
    db = Database(tmp_path / "state")
    seed(db)
    original_remove = maintenance._remove

    def blocked_logs(root: Path, relative: Path) -> bool:
        if relative == Path("logs"):
            raise PermissionError("simulated log permissions")
        return original_remove(root, relative)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_remove", blocked_logs)
        result = delete_history(db, confirmed=True)
    assert result["history_deleted"] is True
    assert result["cleanup_complete"] is False
    assert result["cleanup_errors"] == [{"path": "logs", "error": "PermissionError"}]
    assert history_stats(db)["tables"]["briefs"] == 0
    assert (db.directory / "logs/diagnostic.log").exists()
    assert (db.directory / "objects").is_dir()
    assert delete_history(db, confirmed=True)["cleanup_complete"] is True
    assert not (db.directory / "logs").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junctions")
def test_cache_cleanup_unlinks_an_internal_junction(tmp_path: Path) -> None:
    import _winapi

    db = Database(tmp_path / "state")
    seed(db)
    external = tmp_path / "external"
    external.mkdir()
    marker = external / "keep.txt"
    marker.write_text("keep")
    junction = db.directory / "runs/run_finished/project/external"
    _winapi.CreateJunction(str(external), str(junction))
    result = clear_caches(db)
    assert "runs/run_finished/project" in result["removed"]
    assert marker.read_text() == "keep"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory sharing modes")
def test_cleanup_pin_rejects_directory_replacement(tmp_path: Path) -> None:
    from handoff.infrastructure.windows_cleanup import _pin_directory

    original = tmp_path / "original"
    relocated = tmp_path / "relocated"
    original.mkdir()
    with _pin_directory(original), pytest.raises(PermissionError):
        original.rename(relocated)
    original.rename(relocated)
    assert relocated.is_dir()
