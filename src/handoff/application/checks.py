"""Manage check approval, queued executions and the evidence saved for each run.

Infrastructure performs process execution; domain rules assess freshness. Keeping
reservation separate from execution lets the CLI wait while the GUI uses a worker.
"""

import json
import os
import uuid
from collections.abc import Callable
from typing import Any

from handoff.application.context import Workspace, new_id, versions
from handoff.domain.errors import (
    CheckConflict,
    HandOffError,
    NotFound,
    UntrustedCheck,
)
from handoff.domain.evidence import evidence_freshness
from handoff.domain.models import (
    DecisionSet,
    ProjectConfig,
)
from handoff.infrastructure.common import canonical, fingerprint, now


class CheckService:
    """Coordinate local run records using injected task lookup and branch validation."""

    def __init__(
        self,
        workspace: Workspace,
        get_task: Callable[[str | None], dict[str, Any]],
        assert_active_branch: Callable[[dict[str, Any]], None],
    ) -> None:
        """Share storage and App callbacks without importing the App class back here."""
        self.workspace = workspace
        self.get_task = get_task
        self.assert_active_branch = assert_active_branch

    def recover_abandoned_runs(self) -> None:
        """Make abandoned work terminal without restarting it or killing an old PID."""
        # The process-held lease cannot be confused with a subsequently reused PID.
        # Older records without a lease get a conservative liveness-only fallback.
        with self.workspace.db.lock(), self.workspace.db.connect() as connection:
            for row in connection.execute(
                "SELECT * FROM check_runs WHERE lifecycle IN ('queued','running')"
            ):
                run = json.loads(row["payload"])
                if run.get("owner_lease"):
                    if self.workspace.db.owner_alive(run["owner_lease"]):
                        continue
                elif self._legacy_owner_alive(run.get("owner_pid", 0)):
                    continue
                run.update(
                    lifecycle="interrupted",
                    verdict="execution_error",
                    reason="Owning process exited; abandoned work is not resumed.",
                    finished_at=now(),
                )
                connection.execute(
                    "UPDATE check_runs SET lifecycle='interrupted',verdict='execution_error',payload=? WHERE run_id=?",
                    (canonical(run), run["run_id"]),
                )

    @staticmethod
    def _legacy_owner_alive(owner_pid: int) -> bool:
        """Check older PID-only ownership records without sending a terminating signal."""
        if owner_pid <= 0:
            return False
        try:
            os.kill(owner_pid, 0)
            return True
        except (ProcessLookupError, ValueError):
            return False
        except PermissionError:
            return True

    def _execution(self, check_id: str, config: ProjectConfig) -> dict[str, Any]:
        """Resolve a configured recipe into the exact runtime/helper execution identity."""
        from handoff.infrastructure.checks import execution_definition

        if check_id not in config.checks:
            raise NotFound("No supported check has this ID.", {"check_id": check_id})
        return execution_definition(config.checks[check_id].model_dump(mode="json"))

    def inspect_check(self, check_id: str) -> dict[str, Any]:
        """Describe the current execution definition without trusting or running it."""
        config, _ = self.workspace.collection(self.workspace.capture("brief_inputs"))
        return self._execution(check_id, config)

    def trust_check(self, check_id: str) -> dict[str, Any]:
        """Approve this execution definition locally; shared configuration grants no trust."""
        with self.workspace.db.lock():
            config, _ = self.workspace.collection(self.workspace.capture("brief_inputs"))
            definition = self._execution(check_id, config)
            trust = {
                "check_id": check_id,
                "execution_fingerprint": definition["fingerprint"],
                "definition": definition,
                "trusted_at": now(),
            }
            with self.workspace.db.connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO local_trust VALUES (?,?,?)",
                    (check_id, definition["fingerprint"], canonical(trust)),
                )
            return trust

    def create_check_run(
        self, check_id: str, task_id: str | None = None, request_id: str | None = None
    ) -> dict[str, Any]:
        """Save a queued execution with fixed inputs, or return a recognized retry.

        Require an active task, no other pending run, and local approval of the
        current execution definition. Capture inputs now and retain that definition
        for execute_check_run(); later working-file edits do not replace these inputs.
        Separating creation/execution supports both CLI waits and GUI workers.
        """
        request_id = request_id or uuid.uuid4().hex
        with self.workspace.db.lock():
            task = self.get_task(task_id)
            body = {"check_id": check_id, "task_id": task["task_id"]}
            # A retry must recover its reservation before checking for other pending work.
            previous = self.workspace.request("create_check_run", request_id, body)
            if previous:
                return self._stored_run(previous)
            self.assert_active_branch(task)
            pending = self.workspace.db.rows(
                "SELECT run_id FROM check_runs WHERE lifecycle IN ('queued','running')"
            )
            if pending:
                raise CheckConflict(
                    "One verifier is already queued or running.", {"run_id": pending[0]["run_id"]}
                )
            snapshot = self.workspace.capture(task=task)
            config, decisions = self.workspace.collection(snapshot)
            definition = self._execution(check_id, config)
            # Approval is tied to this definition's fingerprint, not just its
            # name. A recipe/runtime change cannot reuse an unrelated approval.
            trust = self.workspace.db.rows(
                "SELECT check_id FROM local_trust WHERE check_id=? AND execution_fingerprint=?",
                (check_id, definition["fingerprint"]),
            )
            if not trust:
                raise UntrustedCheck(
                    "Review and trust this exact check definition locally before running it.",
                    {
                        "check_id": check_id,
                        "execution_fingerprint": definition["fingerprint"],
                        "definition": definition,
                    },
                )
            run = {
                # Lifecycle tracks execution progress; verdict is unknown until execution.
                "schema_version": 1,
                "run_id": new_id("run"),
                "task_id": task["task_id"],
                "check_id": check_id,
                "lifecycle": "queued",
                "verdict": None,
                # Content/version identities support later freshness comparisons.
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_observation": snapshot["metadata"],
                "decision_versions": versions(decisions),
                "execution_fingerprint": definition["fingerprint"],
                "pinned_recipe": definition,  # Use this saved definition when execution begins.
                "created_at": now(),
                # Ownership supports interruption recovery; request fields support retries.
                "owner_pid": os.getpid(),
                "owner_lease": self.workspace.owner_lease,
                "request_id": request_id,
                "request_hash": fingerprint(body),
            }
            with self.workspace.db.connect() as connection:
                # Save inputs, queued state and retry mapping together before any
                # process starts. Later execution uses these reserved inputs.
                self.workspace.save_capture(connection, snapshot, decisions)
                connection.execute(
                    "INSERT INTO check_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        run["run_id"],
                        task["task_id"],
                        check_id,
                        "queued",
                        None,
                        snapshot["snapshot_id"],
                        definition["fingerprint"],
                        request_id,
                        fingerprint(body),
                        canonical(run),
                    ),
                )
                self.workspace.save_request(
                    connection, "create_check_run", request_id, body, run["run_id"]
                )
            return run

    def _stored_run(self, run_id: str) -> dict[str, Any]:
        """Read a saved run without executing it or assessing current freshness."""
        rows = self.workspace.db.rows("SELECT payload FROM check_runs WHERE run_id=?", (run_id,))
        if not rows:
            raise NotFound("Unknown check run.")
        return json.loads(rows[0]["payload"])

    def execute_check_run(self, run_id: str, cancel_event: Any = None) -> dict[str, Any]:
        """Execute one saved queued run and persist its outcome.

        Claim the run under the checkout lock so competing callers cannot launch
        it twice. Release the lock during process execution, then reacquire it to
        save the result. Repeated calls return stored state, including running or
        finished state, rather than rerunning the test. Inputs stay pinned to the
        snapshot and execution definition reserved by create_check_run().
        """
        from handoff.infrastructure.checks import execute

        with self.workspace.db.lock():
            run = self._stored_run(run_id)
            if run["lifecycle"] != "queued":
                return run
            run.update(
                lifecycle="running",
                owner_pid=os.getpid(),
                owner_lease=self.workspace.owner_lease,
                started_at=now(),
            )
            with self.workspace.db.connect() as connection:
                connection.execute(
                    "UPDATE check_runs SET lifecycle='running',payload=? WHERE run_id=?",
                    (canonical(run), run_id),
                )
        # The running claim is committed and the lock is released. Execute copied
        # captured files, not today's live working tree, in this run's directory.
        try:
            result = execute(
                self.workspace.snapshot(run["snapshot_id"]),
                self.workspace.objects,
                self.workspace.state_dir / "runs" / run_id,
                run["pinned_recipe"],
                cancel_event=cancel_event,
            )
        except Exception as exc:
            # Execution failure is different from a test assertion failing.
            result = {
                "verdict": "execution_error",
                "reason": f"Verifier failed: {type(exc).__name__}",
                "finished_at": now(),
            }
        # Finished describes lifecycle, not success: preserve the returned verdict.
        run.update(result, lifecycle="finished")
        with self.workspace.db.lock(), self.workspace.db.connect() as connection:
            connection.execute(
                "UPDATE check_runs SET lifecycle='finished',verdict=?,payload=? WHERE run_id=?",
                (run["verdict"], canonical(run), run_id),
            )
        return run

    def decorate_run(
        self,
        run: dict[str, Any],
        snapshot: dict[str, Any] | None,
        config: ProjectConfig | None,
        decisions: DecisionSet | None,
    ) -> dict[str, Any]:
        """Add current applicability without rewriting the recorded test outcome.

        Missing capture or execution inputs yield unknown freshness, not a new
        failing test result. The domain function owns that comparison policy.
        """
        try:
            execution = self._execution(run["check_id"], config) if config else None
        except HandOffError:
            # A missing/invalid current definition means applicability is unknown;
            # it must not rewrite what the earlier execution actually reported.
            execution = None
        return {
            **run,
            "freshness": evidence_freshness(
                run,
                snapshot,
                versions(decisions) if decisions else None,
                execution["fingerprint"] if execution else None,
            ),
        }

    def check_run(self, run_id: str) -> dict[str, Any]:
        """Read a historical run and assess freshness from a new full-project capture."""
        run = self._stored_run(run_id)
        try:
            snapshot = self.workspace.capture(task=self.get_task(run["task_id"]))
            config, decisions = self.workspace.collection(snapshot)
            return self.decorate_run(run, snapshot, config, decisions)
        except HandOffError:
            return {**run, "freshness": "unknown"}
