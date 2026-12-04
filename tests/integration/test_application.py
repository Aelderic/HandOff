"""Exercise task, guidance, publication and check workflows through the App API.

Tests use real Git files and SQLite history in temporary directories. Selected
failure points are replaced to verify retry recovery and evidence preservation.
"""

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import handoff.application.proposals as application_module
from handoff.adapters.claude_code import run_hook
from handoff.application import App
from handoff.domain.errors import (
    ActiveTaskConflict,
    BranchChanged,
    BudgetTooSmall,
    CheckConflict,
    HandOffError,
    InvalidDecisionSet,
    SaveConflict,
    SessionConflict,
    StorageUnavailable,
    UntrustedCheck,
)
from handoff.domain.models import DecisionSet
from handoff.domain.selection import build_brief
from handoff.infrastructure.common import canonical, digest

# Reuse the public demo fixture so these workflows exercise its actual rule/check.
EXAMPLE = Path(__file__).resolve().parents[2] / "examples/customer-project"


def git(root: Path, *arguments: str) -> str:
    """Run a Git command in the test checkout and return its standard output."""
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def app(tmp_path: Path) -> App:
    """Give each test a committed customer project and an independent HandOff database."""
    root = tmp_path / "checkout"
    shutil.copytree(EXAMPLE, root)
    git(root, "init", "--initial-branch=main")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return App(root, state_dir=tmp_path / "private-state")


def change_importer(app: App) -> None:
    """Change captured bytes without changing importer behavior, to test observation."""
    with (app.root / "customer_app/importer.py").open("a") as stream:
        stream.write("\n# An observed task-time edit.\n")


def candidate(decision_id: str = "new-rule", body: str = "Preserve documented labels.") -> str:
    """Build proposed Markdown for publication tests; it does not write a shared file."""
    return f"""---
schema_version: 1
id: {decision_id}
status: proposed
applies_to: ["customer_app/**"]
checks: []
supersedes: []
---
# Proposed label handling

## Decision

{body}
"""


def test_start_retry_is_persisted_and_cannot_replace_task(app: App) -> None:
    # Reopen the application to prove retry identity is durable, not an in-memory cache.
    first = app.start_task("Report counts", ["customer_app/reports.py"], request_id="start-once")
    assert (
        app.start_task("Report counts", ["customer_app/reports.py"], request_id="start-once")
        == first
    )
    reopened = App(app.root, state_dir=app.state_dir)
    assert (
        reopened.start_task("Report counts", ["customer_app/reports.py"], request_id="start-once")
        == first
    )
    with pytest.raises(SaveConflict):
        app.start_task("Different request", [], request_id="start-once")
    with pytest.raises(ActiveTaskConflict):
        app.start_task("Another task", [])
    assert len(app.db.rows("SELECT task_id FROM tasks")) == 1


def test_check_retry_reserves_one_run_and_different_action_conflicts(app: App) -> None:
    app.start_task("Report counts", [])
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros", request_id="check-once")
    assert app.create_check_run("preserve-leading-zeros", request_id="check-once") == run
    with pytest.raises(CheckConflict) as conflict:
        app.create_check_run("preserve-leading-zeros", request_id="check-twice")
    assert conflict.value.details["run_id"] == run["run_id"]
    with pytest.raises(SaveConflict):
        app.create_check_run("different-check", request_id="check-once")
    assert len(app.db.rows("SELECT run_id FROM check_runs")) == 1


def test_recipe_edit_requires_new_local_trust(app: App) -> None:
    app.start_task("Report counts", [])
    trusted = app.trust_check("preserve-leading-zeros")
    config_path = app.root / ".handoff/config.toml"
    # Even a timeout edit changes the approved execution definition. Trust belongs
    # to that exact definition, not merely to the stable check name.
    config_path.write_text(
        config_path.read_text().replace("timeout_seconds = 30", "timeout_seconds = 29")
    )
    with pytest.raises(UntrustedCheck) as result:
        app.create_check_run("preserve-leading-zeros")
    assert result.value.details["execution_fingerprint"] != trusted["execution_fingerprint"]
    assert not app.db.rows("SELECT run_id FROM check_runs")


def test_proposal_stays_private_until_publication_then_retries_once(app: App) -> None:
    proposed = app.create_proposal(candidate(), ["private-note:one"])
    target = app.root / "docs/decisions/new-rule.md"
    assert not target.exists()
    published = app.publish_proposal(proposed["proposal_id"], request_id="publish-once")
    assert published["status"] == "published"
    assert target.read_text() == candidate()
    assert app.publish_proposal(proposed["proposal_id"], request_id="publish-once") == published
    with pytest.raises(SaveConflict):
        app.publish_proposal(
            proposed["proposal_id"], expected_hash="different", request_id="publish-once"
        )
    assert len(app.db.rows("SELECT * FROM requests WHERE operation='publish_proposal'")) == 1
    assert git(app.root, "status", "--porcelain")


def test_publication_expected_hash_conflict_preserves_external_bytes(app: App) -> None:
    target = app.root / "docs/decisions/new-rule.md"
    original = (
        candidate(body="An external editor's existing wording.").replace("\n", "\r\n").encode()
    )
    target.write_bytes(original)
    proposed = app.create_proposal(candidate())
    with pytest.raises(SaveConflict):
        app.publish_proposal(proposed["proposal_id"], request_id="publish-conflict")
    assert target.read_bytes() == original
    published = app.publish_proposal(
        proposed["proposal_id"],
        expected_hash=digest(original),
        request_id="publish-reviewed",
    )
    assert published["status"] == "published"
    assert target.read_text() == candidate()


def test_publication_recovers_crash_after_file_before_database(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Files and SQLite do not share a transaction. Simulate the gap between a
    # successful document write and saved completion, then retry after reopening.
    proposed = app.create_proposal(candidate())
    target = app.root / "docs/decisions/new-rule.md"
    original_write = application_module.atomic_write

    def write_then_crash(path: Path, content: bytes, mode: int = 0o600) -> None:
        original_write(path, content, mode)
        raise OSError("Simulated process interruption after authoritative file write")

    monkeypatch.setattr(application_module, "atomic_write", write_then_crash)
    with pytest.raises(OSError):
        app.publish_proposal(proposed["proposal_id"], request_id="recover-publication")
    assert target.read_text() == candidate()
    assert app.proposals()[0]["status"] == "draft"
    assert app.proposals()[0]["published_hash"] == digest(candidate().encode())
    monkeypatch.setattr(application_module, "atomic_write", original_write)
    reopened = App(app.root, state_dir=app.state_dir)
    result = reopened.publish_proposal(proposed["proposal_id"], request_id="recover-publication")
    assert result["status"] == "published"
    assert len(reopened.db.rows("SELECT * FROM requests WHERE operation='publish_proposal'")) == 1


def test_publication_crash_conflicting_recovery_does_not_overwrite(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposed = app.create_proposal(candidate())
    original_write = application_module.atomic_write

    def write_then_crash(path: Path, content: bytes, mode: int = 0o600) -> None:
        original_write(path, content, mode)
        raise OSError("Simulated interruption")

    monkeypatch.setattr(application_module, "atomic_write", write_then_crash)
    with pytest.raises(OSError):
        app.publish_proposal(proposed["proposal_id"], request_id="recover-conflict")
    target = app.root / "docs/decisions/new-rule.md"
    external = candidate(body="A subsequent external edit must survive recovery.")
    target.write_text(external)
    monkeypatch.setattr(application_module, "atomic_write", original_write)
    with pytest.raises(SaveConflict):
        app.publish_proposal(proposed["proposal_id"], request_id="recover-conflict")
    assert target.read_text() == external


def test_publication_index_failure_retains_file_and_can_reindex(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposed = app.create_proposal(candidate())
    original_sync = app._proposals.refresh_index

    def fail_index() -> dict[str, Any]:
        raise StorageUnavailable("Simulated unavailable index")

    monkeypatch.setattr(app._proposals, "refresh_index", fail_index)
    result = app.publish_proposal(proposed["proposal_id"], request_id="write-first")
    assert result["status"] == "published"
    assert result["index_refresh_pending"]
    assert result["index_error"]["code"] == "storage_unavailable"
    assert (app.root / "docs/decisions/new-rule.md").read_text() == candidate()
    monkeypatch.setattr(app._proposals, "refresh_index", original_sync)
    app.sync_index()
    assert len(app.decisions()) == 2
    assert app.proposals()[0]["status"] == "published"


def test_closed_task_review_remains_its_final_record_after_live_edits(app: App) -> None:
    task = app.start_task("Report counts", ["customer_app/reports.py"])
    app.prepare_task()
    change_importer(app)
    closed = app.close_task()
    final = app.review_task(task["task_id"])
    (app.root / "customer_app/importer.py").write_text("completely different live bytes\n")
    (app.root / "docs/decisions/customer-identifiers.md").write_text("invalid current decision\n")
    assert app.review_task(task["task_id"]) == final == closed["final_review"]
    assert app.close_task(task["task_id"]) == closed
    with pytest.raises(ActiveTaskConflict):
        app.prepare_task(task["task_id"])


def test_branch_change_blocks_prepare_review_but_explicit_close_records_it(app: App) -> None:
    task = app.start_task("Report counts", [])
    git(app.root, "switch", "-c", "other-branch")
    with pytest.raises(BranchChanged):
        app.prepare_task()
    with pytest.raises(BranchChanged):
        app.review_task()
    closed = app.close_task()
    assert closed["baseline_snapshot_id"] == task["baseline_snapshot_id"]
    assert {"change": "branch_changed_at_explicit_close"} in closed["final_review"]["findings"][
        "policy_changed"
    ]


@pytest.mark.parametrize("policy_edit", ["delete", "narrow"])
def test_initial_gap_and_verification_obligation_survive_policy_edits(
    app: App, policy_edit: str
) -> None:
    app.start_task("Report counts", ["customer_app/reports.py"])
    app.prepare_task()
    change_importer(app)
    path = app.root / "docs/decisions/customer-identifiers.md"
    if policy_edit == "delete":
        path.unlink()
    else:
        path.write_text(path.read_text().replace("customer_app/importer.py", "other/**"))
    findings = app.review_task()["findings"]
    assert findings["missing_initial_guidance"]
    assert findings["policy_changed"]
    assert any(
        item["check_id"] == "preserve-leading-zeros"
        for item in findings["verification_unavailable"]
    )


def test_supplement_supplies_current_guidance_without_erasing_initial_gap(app: App) -> None:
    # Brief 1 covers reporting only; Brief 2 adds the importer. Review must combine
    # current guidance while preserving exactly what the first brief omitted.
    app.start_task("Report counts", ["customer_app/reports.py"])
    initial = app.prepare_task()
    change_importer(app)
    before = app.review_task()["findings"]
    assert before["missing_initial_guidance"] and before["current_guidance_missing"]
    supplement = app.prepare_task(paths=["customer_app/importer.py"])
    assert supplement["receipt"]["sequence"] == initial["receipt"]["sequence"] + 1
    after = app.review_task()["findings"]
    assert after["missing_initial_guidance"] == before["missing_initial_guidance"]
    assert not after["current_guidance_missing"]
    assert app.briefs()[0]["receipt"]["decision_versions"] == []


def test_delivery_observations_do_not_rewrite_prepared_receipts(app: App) -> None:
    # Export and adapter return are later events. They must not alter the original
    # selection receipt or be mistaken for proof that guidance was understood.
    app.start_task("Edit importer", ["customer_app/importer.py"])
    prepared = app.prepare_task()
    original_receipt = prepared["receipt"]
    assert app.briefs()[0]["delivery_state"] == "prepared"
    with pytest.raises(SaveConflict):
        app.record_delivery(prepared["brief_id"], "exported", "wrong-hash")
    app.record_delivery(prepared["brief_id"], "exported", original_receipt["text_sha256"])
    brief = app.briefs()[0]
    assert brief["delivery_state"] == "exported"
    assert brief["receipt"] == original_receipt
    assert app.review_task()["findings"]["delivery_unconfirmed"]
    app.record_delivery(prepared["brief_id"], "adapter_returned", original_receipt["text_sha256"])
    assert not app.review_task()["findings"]["delivery_unconfirmed"]


def test_prompt_reuses_only_the_last_confirmed_brief_in_its_generation(app: App) -> None:
    session = "hook-session"
    app.start_task("Change the importer", ["customer_app/importer.py"], session_id=session)

    def emit(name: str = "UserPromptSubmit", **fields: str) -> str:
        payload = {"hook_event_name": name, "cwd": str(app.root), "session_id": session, **fields}
        output, error = io.StringIO(), io.StringIO()
        run_hook(app, io.StringIO(json.dumps(payload)), output, error)
        assert not error.getvalue()
        return (
            json.loads(output.getvalue()).get("hookSpecificOutput", {}).get("additionalContext", "")
        )

    # Preparing or exporting a brief gives no evidence of a return to this host.
    explicit = app.prepare_task()
    app.record_delivery(explicit["brief_id"], "exported", explicit["receipt"]["text_sha256"])
    initial = emit(prompt="First prompt")
    assert initial == explicit["text"]
    assert emit(prompt="Different prompt") == ""
    assert len(app.briefs()) == 2

    # A change outside the rendered brief still gets validated. A quiet hook
    # should neither save a new brief nor retain unreferenced source bytes.
    config = app.root / ".handoff/config.toml"
    config.write_bytes(config.read_bytes() + b"\n# project note\n")
    objects = set(app.objects.root.rglob("*"))
    assert emit(prompt="Check again") == ""
    assert set(app.objects.root.rglob("*")) == objects
    assert len(app.briefs()) == 2

    rule = app.root / "docs/decisions/customer-identifiers.md"
    original = rule.read_text()
    rule.write_text(
        original.replace("Keep customer identifiers as strings.", "Preserve every digit.")
    )
    revised = emit(prompt="Continue")
    assert "Preserve every digit." in revised and revised != initial
    rule.write_text(original)
    assert emit(prompt="Continue") == initial
    assert emit("SessionStart", source="compact") == initial
    assert emit(prompt="Next") == ""
    assert app.prepare_task()["delivery_state"] == "prepared"


def test_unconfirmed_hook_brief_makes_a_later_reversion_eligible_again(app: App) -> None:
    app.start_task("Record changes", ["customer_app/importer.py"], session_id="session")

    def prepare() -> dict[str, Any]:
        return app.prepare_task(kind="brief_inputs", reuse_returned=True)

    original = prepare()
    app.record_delivery(
        original["brief_id"], "adapter_returned", original["receipt"]["text_sha256"]
    )
    source = app.root / "docs/decisions/customer-identifiers.md"
    content = source.read_bytes()
    source.write_bytes(content.replace(b"as strings", b"as text"))
    # A write or its receipt can fail. The host may have seen this revision.
    assert prepare()["delivery_state"] == "prepared"
    source.write_bytes(content)
    restored = prepare()
    assert restored["text"] == original["text"] and restored["delivery_state"] == "prepared"


def test_later_export_preserves_observed_adapter_delivery(app: App) -> None:
    app.start_task("Edit importer", ["customer_app/importer.py"])
    prepared = app.prepare_task()
    for event in ("adapter_returned", "exported"):
        app.record_delivery(prepared["brief_id"], event, prepared["receipt"]["text_sha256"])
    brief = app.briefs()[0]
    assert [item["event"] for item in brief["deliveries"]] == ["adapter_returned", "exported"]
    assert brief["delivery_state"] == "adapter_returned"
    assert not app.review_task()["findings"]["delivery_unconfirmed"]


def test_no_unsupported_delivery_observed_claim_without_host_evidence(app: App) -> None:
    app.start_task("Edit importer", [])
    brief = app.prepare_task()
    with pytest.raises(HandOffError):
        app.record_delivery(brief["brief_id"], "delivery_observed", brief["receipt"]["text_sha256"])


def test_session_reset_and_rebind_preserve_baseline_and_reset_context(app: App) -> None:
    # A context reset changes which briefs count as current guidance, not which
    # starting project contents define this task's changes.
    task = app.start_task("Edit importer", ["customer_app/importer.py"], session_id="session-a")
    app.prepare_task()
    change_importer(app)
    assert not app.review_task()["findings"]["current_guidance_missing"]
    unchanged = app.bind_session("session-a")
    assert unchanged["context_generation"] == task["context_generation"]
    reset = app.bind_session("session-a", reset=True)
    assert reset["context_generation"] == task["context_generation"] + 1
    assert app.review_task()["findings"]["current_guidance_missing"]
    assert not app.review_task()["findings"]["missing_initial_guidance"]
    with pytest.raises(SessionConflict):
        app.bind_session("session-b")
    rebound = app.rebind_session("session-b")
    assert rebound["context_generation"] == reset["context_generation"] + 1
    assert rebound["baseline_snapshot_id"] == task["baseline_snapshot_id"]
    for invalid in ("", "x" * 513):
        with pytest.raises(HandOffError):
            app.rebind_session(invalid)


def test_tool_identity_deduplication_is_scoped_to_context_generation(app: App) -> None:
    app.start_task("Edit importer", [], session_id="session-a")
    first = app.mark_pending("PostToolUse", event_id="tool-1")
    duplicate = app.mark_pending("PostToolUse", event_id="tool-1")
    assert not first["duplicate"] and duplicate["duplicate"]
    app.bind_session("session-a", reset=True)
    assert not app.mark_pending("PostToolUse", event_id="tool-1")["duplicate"]
    assert len(app.db.rows("SELECT * FROM observations")) == 2


@pytest.mark.parametrize("lifecycle", ["queued", "running"])
def test_abandoned_runs_become_interrupted_without_execution(app: App, lifecycle: str) -> None:
    app.start_task("Edit importer", [])
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    # A reused/live PID cannot keep work owned by an abandoned lease alive.
    run.update(lifecycle=lifecycle, owner_pid=os.getpid(), owner_lease="a" * 32 + ".lock")
    with app.db.connect() as connection:
        connection.execute(
            "UPDATE check_runs SET lifecycle=?,payload=? WHERE run_id=?",
            (lifecycle, canonical(run), run["run_id"]),
        )
    reopened = App(app.root, state_dir=app.state_dir)
    recovered = reopened.check_run(run["run_id"])
    assert recovered["lifecycle"] == "interrupted"
    assert recovered["verdict"] == "execution_error"
    assert not (app.state_dir / "runs" / run["run_id"]).exists()
    assert reopened.execute_check_run(run["run_id"])["lifecycle"] == "interrupted"


def test_malformed_current_decision_blocks_guidance_without_cached_fallback(app: App) -> None:
    app.sync_index()
    task = app.start_task("Edit importer", ["customer_app/importer.py"])
    brief = app.prepare_task()
    (app.root / "docs/decisions/customer-identifiers.md").write_text("malformed current document\n")
    for operation in (app.sync_index, app.decisions, app.prepare_task, app.review_task):
        with pytest.raises(InvalidDecisionSet):
            operation()
    assert not app.doctor()["configuration"]["valid"]
    assert app.briefs()[0]["receipt"] == brief["receipt"]
    assert app.task()["baseline_snapshot_id"] == task["baseline_snapshot_id"]
    index_status = json.loads(
        app.db.rows("SELECT payload FROM settings WHERE key='index_status'")[0]["payload"]
    )
    assert index_status["valid"] is False


def test_reindex_preserves_all_retained_personal_evidence(app: App) -> None:
    app.start_task("Edit importer", ["customer_app/importer.py"])
    app.prepare_task()
    app.create_proposal(candidate())
    app.trust_check("preserve-leading-zeros")
    app.create_check_run("preserve-leading-zeros")
    retained = {
        table: app.db.rows(f"SELECT * FROM {table}")
        for table in (
            "tasks",
            "briefs",
            "brief_decisions",
            "proposals",
            "check_runs",
            "decision_versions",
        )
    }
    app.sync_index()
    app.sync_index()
    for table, rows in retained.items():
        assert app.db.rows(f"SELECT * FROM {table}") == rows


def test_shared_check_configuration_change_is_a_policy_finding(app: App) -> None:
    app.start_task("Review importer configuration", [])
    config = app.root / ".handoff/config.toml"
    config.write_text(config.read_text().replace("timeout_seconds = 30", "timeout_seconds = 29"))
    review = app.review_task()
    assert ".handoff/config.toml" in review["changed_paths"]
    assert any(
        item["change"] in {"configuration_changed", "check_configuration_changed"}
        for item in review["findings"]["policy_changed"]
    )


@pytest.mark.parametrize("lifecycle", ["queued", "running"])
def test_live_owner_lease_prevents_false_interruption_despite_stale_pid(
    app: App, lifecycle: str
) -> None:
    app.start_task("Edit importer", [])
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    assert run["owner_lease"] == app.owner_lease
    run.update(lifecycle=lifecycle, owner_pid=0)
    with app.db.connect() as connection:
        connection.execute(
            "UPDATE check_runs SET lifecycle=?,payload=? WHERE run_id=?",
            (lifecycle, canonical(run), run["run_id"]),
        )
    reopened = App(app.root, state_dir=app.state_dir)
    retained = reopened.check_run(run["run_id"])
    assert retained["lifecycle"] == lifecycle
    assert retained["verdict"] is None
    assert retained["owner_lease"] == run["owner_lease"]
    assert not (app.state_dir / "runs" / run["run_id"]).exists()


@pytest.mark.parametrize("lifecycle", ["queued", "running"])
def test_legacy_abandoned_run_without_lease_uses_conservative_pid_fallback(
    app: App, lifecycle: str
) -> None:
    app.start_task("Edit importer", [])
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    run.pop("owner_lease")
    run.update(lifecycle=lifecycle, owner_pid=0)
    with app.db.connect() as connection:
        connection.execute(
            "UPDATE check_runs SET lifecycle=?,payload=? WHERE run_id=?",
            (lifecycle, canonical(run), run["run_id"]),
        )
    reopened = App(app.root, state_dir=app.state_dir)
    recovered = reopened.check_run(run["run_id"])
    assert recovered["lifecycle"] == "interrupted"
    assert recovered["verdict"] == "execution_error"
    assert not (app.state_dir / "runs" / run["run_id"]).exists()


def test_each_artifact_keeps_its_capture_observation_when_content_is_reused(app: App) -> None:
    # Empty Git commits change HEAD but not captured bytes. Reuse content identity
    # while giving each task/brief/run/review its own observation metadata.
    def empty_commit(message: str) -> str:
        git(
            app.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            message,
        )
        return git(app.root, "rev-parse", "HEAD")

    first_head = git(app.root, "rev-parse", "HEAD")
    first = app.start_task("First observation", ["customer_app/importer.py"])
    content_id = first["baseline_snapshot_id"]
    app.close_task()

    second_head = empty_commit("same files, new task observation")
    second = app.start_task("Second observation", ["customer_app/importer.py"])
    assert second["baseline_snapshot_id"] == content_id
    assert second["baseline_observation"]["head"] == second_head
    assert app.task(second["task_id"])["baseline_observation"] == second["baseline_observation"]
    brief = app.prepare_task()
    assert brief["receipt"]["snapshot_id"] == content_id
    assert brief["receipt"]["snapshot_observation"]["head"] == second_head
    assert (
        app.briefs()[0]["receipt"]["snapshot_observation"]
        == brief["receipt"]["snapshot_observation"]
    )

    check_head = empty_commit("same files, new check observation")
    app.trust_check("preserve-leading-zeros")
    queued = app.create_check_run("preserve-leading-zeros")
    assert queued["snapshot_id"] == content_id
    assert queued["snapshot_observation"]["head"] == check_head
    finished = app.execute_check_run(queued["run_id"])
    assert finished["verdict"] == "passed"
    assert finished["snapshot_observation"] == queued["snapshot_observation"]
    review = app.review_task()
    assert review["snapshot_id"] == content_id
    assert review["snapshot_observation"]["head"] == check_head

    final_head = empty_commit("same files, new close observation")
    closed = app.close_task()
    assert closed["final_snapshot_id"] == content_id
    assert closed["final_snapshot_observation"]["head"] == final_head
    assert closed["final_review"]["snapshot_observation"]["head"] == final_head
    # The content record retains its first observation; later artifacts carry
    # their own observations without breaking content identity or freshness.
    assert app.snapshot(content_id)["metadata"]["head"] == first_head
    current = app.check_run(queued["run_id"])
    assert current["freshness"] == "matches_recorded_inputs"
    assert current["snapshot_observation"]["head"] == check_head


@pytest.mark.parametrize(
    ("character", "budget", "paths"),
    [("x", 8000, []), ("界", 8000, ["customer_app/reports.py"]), ("x", 400, [])],
)
def test_start_rejects_description_that_cannot_fit_minimum_brief(
    app: App, character: str, budget: int, paths: list[str]
) -> None:
    config_path = app.root / ".handoff/config.toml"
    config_path.write_text(
        config_path.read_text().replace("max_utf8_bytes = 8000", f"max_utf8_bytes = {budget}")
    )
    envelope_bytes = build_brief("x", paths, DecisionSet()).counters["utf8_bytes"] - 1
    description = character * ((budget - envelope_bytes) // len(character.encode()) + 1)
    # The old description-only bound admitted all these impossible-to-prepare tasks.
    assert len(description.encode()) < 16000
    with pytest.raises(BudgetTooSmall) as rejected:
        app.start_task(description, paths, request_id="too-large-start")
    assert rejected.value.details == {
        "required_size": envelope_bytes + len(description.encode()),
        "limit": budget,
        "decision_ids": [],
    }
    assert rejected.value.code == "budget_too_small"
    assert "task description, paths and brief framing" in rejected.value.message
    assert "required decision guidance" not in rejected.value.message
    assert "Shorten the description or reduce the path list" in rejected.value.message
    assert ("increase the brief budget" in rejected.value.message) == (budget < 8000)
    assert app.active_task() is None
    assert not app.db.rows("SELECT task_id FROM tasks")
    assert not app.db.rows("SELECT * FROM requests WHERE operation='start_task'")
    assert not app.db.rows("SELECT snapshot_id FROM snapshots")
    valid = app.start_task("Report counts", paths, request_id="too-large-start")
    assert valid["state"] == "active"


def test_task_description_that_exactly_fits_the_brief_is_accepted(app: App) -> None:
    paths = ["customer_app/reports.py"]
    envelope_bytes = build_brief("x", paths, DecisionSet()).counters["utf8_bytes"] - 1
    description = "x" * (8000 - envelope_bytes)
    task = app.start_task(description, paths)
    brief = app.prepare_task()
    assert task["description"] == description
    assert brief["receipt"]["counters"]["utf8_bytes"] == 8000


def test_start_leaves_required_decision_overflow_to_preparation(app: App) -> None:
    config_path = app.root / ".handoff/config.toml"
    config_path.write_text(
        config_path.read_text().replace("max_utf8_bytes = 8000", "max_utf8_bytes = 400")
    )
    task = app.start_task("Edit importer", ["customer_app/importer.py"])
    with pytest.raises(BudgetTooSmall) as rejected:
        app.prepare_task()
    assert rejected.value.details["decision_ids"] == ["customer-identifiers"]
    assert "complete brief, including required decision guidance" in rejected.value.message
    assert "Narrow the task scope" in rejected.value.message
    assert "increase the brief budget up to 8,000 UTF-8 bytes" in rejected.value.message
    assert app.active_task()["task_id"] == task["task_id"]
    assert app.briefs() == []


def test_start_retry_retains_task_after_brief_limit_is_lowered(app: App) -> None:
    description = "x" * 400
    task = app.start_task(description, [], request_id="retained-start")
    config_path = app.root / ".handoff/config.toml"
    config_path.write_text(
        config_path.read_text().replace("max_utf8_bytes = 8000", "max_utf8_bytes = 400")
    )
    assert app.start_task(description, [], request_id="retained-start") == task
    assert len(app.db.rows("SELECT task_id FROM tasks")) == 1
