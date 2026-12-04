"""Provide the task, guidance and review actions used by HandOff's interfaces.

This module gathers project contents and decision records, passes them to the
functions that select guidance and find gaps, and saves the results locally.

Operations that acquire the checkout lock cannot interleave their checks and
updates, even when called through different interfaces. Reading project files
and running commands happen outside database write transactions, so slow work
does not keep a database update open while it finishes.
"""

import json
import uuid
from pathlib import Path
from typing import Any

from handoff.application.checks import CheckService
from handoff.application.context import ObservationObjects, Workspace, new_id
from handoff.application.proposals import ProposalService
from handoff.domain.coverage import changed_paths, review_coverage
from handoff.domain.decisions import effective_state, matches_scope
from handoff.domain.errors import (
    ActiveTaskConflict,
    BranchChanged,
    CheckConflict,
    HandOffError,
    NotFound,
    SaveConflict,
    SessionConflict,
)
from handoff.domain.models import (
    DecisionSet,
    ProjectConfig,
    validate_relative_path,
)
from handoff.domain.selection import build_brief
from handoff.infrastructure.common import canonical, digest, fingerprint, now, open_regular
from handoff.infrastructure.git import safe_path
from handoff.infrastructure.snapshots import (
    DEFAULT_POLICY,
    read_regular,
)


class App:
    """Shared use cases for CLI, browser and hooks; interfaces do not decide policy."""

    def __init__(self, root: Path, state_dir: Path | None = None):
        """Open one checkout's storage and connect task, check and proposal services."""
        self.workspace = Workspace(root, state_dir)
        # These attributes reference the workspace's objects; no database or file
        # store is duplicated. Interfaces keep using this single application API.
        self.root = self.workspace.root
        self.state_dir = self.workspace.state_dir
        self.checkout = self.workspace.checkout
        self.db = self.workspace.db
        self.objects = self.workspace.objects
        self.owner_lease = self.workspace.owner_lease
        # Small services share storage and explicit callbacks, avoiding a circular
        # dependency back to this facade for task lookup or index publication.
        self._checks = CheckService(self.workspace, self.task, self._assert_active_branch)
        self._proposals = ProposalService(self.workspace, self.sync_index)
        self._checks.recover_abandoned_runs()

    def snapshot(self, snapshot_id: str) -> dict[str, Any]:
        """Expose a retained snapshot inventory without taking a new capture."""
        return self.workspace.snapshot(snapshot_id)

    def sync_index(self) -> dict[str, Any]:
        """Refresh the current decision index without deleting historical evidence.

        Validate captured source documents first. Invalid current files produce an
        explicit error, not a successful response backed by an older valid index.
        """
        with self.db.lock():
            try:
                snapshot = self.workspace.capture("brief_inputs")
                _, decisions = self.workspace.collection(snapshot)
            except HandOffError as exc:
                # Keep historical evidence, but report invalid current source explicitly.
                # Serving an older valid index here would hide the current error.
                with self.db.connect() as connection:
                    connection.execute(
                        "INSERT OR REPLACE INTO settings VALUES ('index_status',?)",
                        (canonical({"valid": False, "error": exc.as_dict()}),),
                    )
                raise
            with self.db.connect() as connection:
                self.workspace.save_capture(connection, snapshot, decisions)
                connection.execute("DELETE FROM current_decisions")
                for item in decisions.records:
                    connection.execute(
                        "INSERT INTO current_decisions VALUES (?,?,?)",
                        (item.id, item.document_sha256, snapshot["snapshot_id"]),
                    )
                connection.execute(
                    "INSERT OR REPLACE INTO settings VALUES ('index_status',?)",
                    (canonical({"valid": True, "generation": snapshot["snapshot_id"]}),),
                )
            return {
                "generation": snapshot["snapshot_id"],
                "decisions": len(decisions.records),
                "effective": len(decisions.effective),
                "findings": list(decisions.findings),
            }

    def decisions(self) -> list[dict[str, Any]]:
        """Return current document records with their resolved display states."""
        _, decisions = self.workspace.collection(self.workspace.capture("brief_inputs"))
        return [
            {**item.model_dump(mode="json"), "effective_state": effective_state(item, decisions)}
            for item in decisions.records
        ]

    def active_task(self) -> dict[str, Any] | None:
        """Return the checkout's active task payload, or None when no task is active."""
        rows = self.db.rows("SELECT payload FROM tasks WHERE state='active'")
        return json.loads(rows[0]["payload"]) if rows else None

    @staticmethod
    def _task_summary(task: dict[str, Any]) -> dict[str, Any]:
        """Expose navigation metadata without duplicating full captures/documents."""
        keys = (
            "task_id",
            "description",
            "state",
            "paths",
            "baseline_snapshot_id",
            "created_at",
            "closed_at",
            "final_snapshot_id",
            "context_generation",
        )
        return {key: task[key] for key in keys if key in task}

    def workspace_view(self, task_id: str | None = None) -> dict[str, Any]:
        """Observe UI data without saving captures/reviews or executing work.

        One transient full-project observation powers live guidance coverage and
        run freshness. Closed-task reviews retain their original closing meaning;
        top-level check_runs separately assesses those runs against today's inputs.
        Invalid current files remain explicit while retained history stays readable.
        """
        with self.db.lock():
            rows = self.db.rows("SELECT payload FROM tasks ORDER BY rowid DESC LIMIT 100")
            tasks = [json.loads(row["payload"]) for row in rows]
            active = self.active_task()
            selected = (
                self.task(task_id) if task_id is not None else active or next(iter(tasks), None)
            )
            result: dict[str, Any] = {
                "root": str(self.root),
                "observed_at": now(),
                "tasks": [self._task_summary(task) for task in tasks],
                "history_total": self.db.rows("SELECT COUNT(*) AS count FROM tasks")[0]["count"],
                "history_limit": 100,
                "active_task": self._task_summary(active) if active else None,
                "selected_task": self._task_summary(selected) if selected else None,
                "proposals": self.proposals(),
                "briefs": self.briefs(selected["task_id"]) if selected else [],
                "decisions": [],
                "configuration": None,
                "review": selected.get("final_review")
                if selected and selected["state"] == "closed"
                else None,
                "check_runs": [],
                "observation_error": None,
            }
            snapshot = None
            config = None
            decisions = None
            try:
                transient = ObservationObjects()
                snapshot = self.workspace.capture(task=selected, objects=transient)
                config, decisions = self.workspace.collection(snapshot, objects=transient)
                result["decisions"] = [
                    {
                        **item.model_dump(mode="json"),
                        "effective_state": effective_state(item, decisions),
                    }
                    for item in decisions.records
                ]
                result["configuration"] = {
                    "valid": True,
                    "checks": {
                        key: value.model_dump(mode="json") for key, value in config.checks.items()
                    },
                    "budget": config.brief.max_utf8_bytes,
                }
                if selected and selected["state"] == "active":
                    self._assert_active_branch(selected)
                    result["review"] = self._review(selected, snapshot, config, decisions)
            except HandOffError as exc:
                result["observation_error"] = exc.as_dict()
            if selected:
                result["check_runs"] = [
                    self._checks.decorate_run(
                        json.loads(row["payload"]), snapshot, config, decisions
                    )
                    for row in self.db.rows(
                        "SELECT payload FROM check_runs WHERE task_id=? ORDER BY rowid DESC",
                        (selected["task_id"],),
                    )
                ]
            return result

    def check_log(self, run_id: str) -> dict[str, Any]:
        """Read a bounded log for a known run, never a caller-supplied file path."""
        if not self.db.rows("SELECT run_id FROM check_runs WHERE run_id=?", (run_id,)):
            raise NotFound("Unknown check run.")
        path = safe_path(self.state_dir, f"runs/{run_id}/output.log")
        limit = 256 * 1024
        try:
            with open_regular(path) as stream:
                raw = stream.read(limit + 1)
        except (FileNotFoundError, OSError):
            return {"available": False, "text": "", "truncated": False}
        return {
            "available": True,
            "text": raw[:limit].decode("utf-8", errors="replace"),
            "truncated": len(raw) > limit,
        }

    def task(self, task_id: str | None = None) -> dict[str, Any]:
        """Look up an explicit ID or the active task; missing tasks raise NotFound."""
        if task_id is None:
            task = self.active_task()
            if task:
                return task
            raise NotFound(
                "No active task. Start one explicitly before preparing or reviewing work."
            )
        rows = self.db.rows("SELECT payload FROM tasks WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("Unknown task.", {"task_id": task_id})
        return json.loads(rows[0]["payload"])

    def start_task(
        self,
        description: str,
        paths: list[str],
        request_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Save a new active work item with the current project as its starting point.

        paths lists expected affected files relative to the project root; an empty
        list means unknown scope. Reusing request_id with the same inputs returns
        the original task. session_id optionally identifies its host conversation.

        Reject invalid input or conflicting active work before saving a new task.
        Check that the task description and paths fit the configured brief limit;
        prepare_task() selects and budgets decision guidance separately.
        """
        if not description.strip():
            raise HandOffError("Use a nonempty task description.")
        try:
            # The set removes duplicates; sorting makes equivalent path lists share
            # a request fingerprint regardless of the order supplied by an interface.
            paths = sorted({validate_relative_path(path) for path in paths})
        except ValueError as exc:
            raise HandOffError(str(exc)) from exc
        body = {"description": description, "paths": paths, "session_id": session_id}
        request_id = request_id or uuid.uuid4().hex
        with self.db.lock():
            # Check retries before the active-task guard: retrying a successful start
            # should return that task rather than conflict with it.
            existing = self.workspace.request("start_task", request_id, body)
            if existing:
                return self.task(existing)
            active = self.active_task()
            if active:
                raise ActiveTaskConflict(
                    "Another task is active in this checkout.", {"task_id": active["task_id"]}
                )
            # Capture includes pre-existing edits. Comparing to HEAD would wrongly
            # attribute those edits to this task and miss changes across later commits.
            snapshot = self.workspace.capture()
            config, decisions = self.workspace.collection(snapshot)
            # Reject tasks whose text/scope cannot fit even without decision guidance.
            # Reuse the renderer so its framing and UTF-8 accounting cannot drift.
            build_brief(description, paths, DecisionSet(), config.brief.max_utf8_bytes)
            task = {
                "schema_version": 1,
                "task_id": new_id("task"),
                "state": "active",
                "description": description,
                "paths": paths,
                "scope_known": bool(paths),
                "baseline_snapshot_id": snapshot["snapshot_id"],
                "baseline_observation": snapshot["metadata"],
                "baseline_branch": snapshot["metadata"]["branch"],
                "baseline_decisions": decisions.model_dump(mode="json"),
                "context_generation": 1,
                "session_id": session_id,
                "created_at": now(),
                "review_pending": True,
                "request_id": request_id,
                "request_hash": fingerprint(body),
            }
            # Save the baseline, task and retry mapping in one database transaction,
            # after file capture. This is a database commit, not a Git commit.
            with self.db.connect() as connection:
                self.workspace.save_capture(connection, snapshot, decisions)
                connection.execute(
                    "INSERT INTO tasks VALUES (?,?,?,?,?,?,?)",
                    (
                        task["task_id"],
                        "active",
                        description,
                        snapshot["snapshot_id"],
                        request_id,
                        fingerprint(body),
                        canonical(task),
                    ),
                )
                self.workspace.save_request(
                    connection, "start_task", request_id, body, task["task_id"]
                )
            return task

    def _assert_active_branch(self, task: dict[str, Any]) -> None:
        """Reject closed tasks or a changed branch; leave the saved baseline intact."""
        if task["state"] != "active":
            raise ActiveTaskConflict("This task is closed.")
        if self.checkout.state()["branch"] != task["baseline_branch"]:
            raise BranchChanged(
                "The branch changed. Return to the starting branch, or explicitly close and start a new task."
            )

    def prepare_task(
        self,
        task_id: str | None = None,
        budget: int | None = None,
        kind: str = "project",
        paths: list[str] | None = None,
        *,
        reuse_returned: bool = False,
    ) -> dict[str, Any]:
        """Make and save instructions for a task, with a record of how they were made.

        Use the active task if task_id is omitted. Additional paths expand the
        scope for this brief only; they do not change the task's original paths.
        budget can lower the configured byte limit. kind chooses a project capture
        or a smaller brief_inputs capture intended for preparing guidance.

        build_brief() returns instruction text and selection details. This method
        adds task/capture identifiers and saves a new brief. Its receipt records
        which inputs and decision versions were used, not whether anyone received,
        understood or followed the instructions. Earlier briefs are never replaced.
        If required text cannot fit, stop before saving a brief.
        A prompt hook may reuse the most recently returned brief in this context
        when its exact text still matches. Explicit preparations always save a new brief.
        """
        # 1. Coordinate with other HandOff operations using this checkout's storage.
        with self.db.lock():
            # Find the requested task (or active task), then require that it is
            # still active and the checkout is on the task's starting branch.
            task = self.task(task_id)
            self._assert_active_branch(task)
            # 2. Capture current inputs for this preparation. This does not replace
            # the task-start baseline used later to identify changes during the task.
            staged = ObservationObjects() if reuse_returned else None
            snapshot = self.workspace.capture(kind, task, objects=staged)
            # Read settings and decisions from the saved capture, not live files.
            config, decisions = self.workspace.collection(snapshot, objects=staged)
            # Combine original and additional paths, remove duplicates, and sort.
            # Example: reports.py + importer.py lets this brief cover both files.
            selected_paths = sorted(set(task["paths"]) | set(paths or []))
            # 3. Select guidance and build the instruction text in memory.
            # prepared.text holds the instructions; the other fields explain
            # selection and omissions. build_brief() does not save anything.
            prepared = build_brief(
                task["description"],
                selected_paths,
                decisions,
                # A supplied budget may lower the configured limit, but not raise it.
                min(budget, config.brief.max_utf8_bytes)
                if budget is not None
                else config.brief.max_utf8_bytes,
            )
            text_hash = digest(prepared.text.encode())
            if staged is not None:
                previous = self._returned_hook_brief(task, text_hash)
                if previous is not None:
                    return previous
                # Retain the captured files only when saving fresh evidence.
                for raw in staged.values.values():
                    self.objects.put(raw)
            # 4. Number this preparation (1, 2, ...) and give it a unique brief ID.
            briefs = self.briefs(task["task_id"])
            sequence = len(briefs) + 1
            brief_id = new_id("brief")
            # 5. Build the receipt: evidence of what inputs produced these instructions.
            receipt = {
                # Copy included decision versions, selection/omission reasons,
                # counters and policy version. Keep instruction text outside the receipt.
                **prepared.model_dump(mode="json", exclude={"text"}),
                # Receipt format, identities, and preparation number within this task.
                "schema_version": 1,
                "brief_id": brief_id,
                "task_id": task["task_id"],
                "sequence": sequence,
                # Label the working context, so guidance from before a context reset
                # is not automatically counted as guidance for the new context.
                "context_generation": task["context_generation"],
                # Identify this preparation's capture, its time/Git state, and mode.
                # This snapshot may differ from the task's original baseline.
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_observation": snapshot["metadata"],
                "snapshot_kind": kind,
                # Fingerprint of the exact instruction text, followed by preparation time.
                "text_sha256": text_hash,
                "prepared_at": now(),
                # Save the paths actually used for selection. Empty means unknown scope.
                "scope": selected_paths,
                "scope_known": bool(selected_paths),
            }
            # Package the instructions and receipt together for storage and return.
            brief = {
                "brief_id": brief_id,
                "task_id": task["task_id"],
                "text": prepared.text,  # The actual Markdown instructions from build_brief().
                "receipt": receipt,
                # Preparation is recorded here; export/delivery events are separate.
                "delivery_state": "prepared",
            }
            # 6. Save related database records together; roll them back if a write fails.
            with self.db.connect() as connection:
                # Save the capture inventory and decision versions. File bytes were
                # already retained in objects/ during capture().
                self.workspace.save_capture(connection, snapshot, decisions)
                # Store searchable fields and instruction text in their own columns.
                # canonical(brief) also saves the full package, including its receipt,
                # as JSON in the payload column. There is no separate receipt table.
                connection.execute(
                    "INSERT INTO briefs VALUES (?,?,?,?,?,?,?,?)",
                    (
                        brief_id,
                        task["task_id"],
                        snapshot["snapshot_id"],
                        sequence,
                        task["context_generation"],
                        prepared.text,
                        receipt["text_sha256"],
                        canonical(brief),
                    ),
                )
                # Link this brief to each included decision's exact document version.
                # The hash matters because a decision's wording can change under one ID.
                for item in prepared.decision_versions:
                    connection.execute(
                        "INSERT INTO brief_decisions VALUES (?,?,?)",
                        (brief_id, item["decision_id"], item["document_sha256"]),
                    )
            # Database save succeeded. Return the instructions and their receipt.
            return brief

    def _returned_hook_brief(self, task: dict[str, Any], text_hash: str) -> dict[str, Any] | None:
        """Find an identical confirmed return with no later, possibly unconfirmed hook brief."""
        rows = self.db.rows(
            """
            SELECT last.payload FROM (
                SELECT b.task_id, b.sequence, b.text_sha256, b.payload
                FROM deliveries AS d JOIN briefs AS b USING (brief_id)
                WHERE b.task_id=? AND b.context_generation=? AND d.event='adapter_returned'
                ORDER BY d.rowid DESC LIMIT 1
            ) AS last
            WHERE last.text_sha256=? AND NOT EXISTS (
                SELECT 1 FROM briefs AS newer JOIN snapshots AS s USING (snapshot_id)
                WHERE newer.task_id=last.task_id AND newer.sequence>last.sequence
                  AND s.kind='brief_inputs'
            )
            """,
            (task["task_id"], task["context_generation"], text_hash),
        )
        if not rows:
            return None
        return {**json.loads(rows[0]["payload"]), "delivery_state": "adapter_returned"}

    def briefs(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Read briefs in preparation order and attach their recorded delivery events.

        Stored text/receipts are unchanged. The returned delivery_state summarizes
        later observations, with adapter_returned taking priority over export.
        """
        task = self.task(task_id)
        rows = self.db.rows(
            "SELECT payload FROM briefs WHERE task_id=? ORDER BY sequence", (task["task_id"],)
        )
        briefs = [json.loads(row["payload"]) for row in rows]
        for brief in briefs:
            brief["deliveries"] = self.db.rows(
                "SELECT event,text_sha256,created_at FROM deliveries WHERE brief_id=? ORDER BY created_at",
                (brief["brief_id"],),
            )
            # A later export cannot retract an already observed adapter return.
            # Preserve every event while summarizing the strongest supported observation.
            if any(item["event"] == "adapter_returned" for item in brief["deliveries"]):
                brief["delivery_state"] = "adapter_returned"
            else:
                brief["delivery_state"] = "exported" if brief["deliveries"] else "prepared"
        return briefs

    def record_delivery(self, brief_id: str, event: str, text_hash: str) -> dict[str, Any]:
        """Return a saved exported or adapter_returned event for one brief ID.

        text_hash must equal the prepared UTF-8 text's SHA-256. This records an
        observed handoff operation; it does not establish recipient understanding.
        """
        if event not in {"exported", "adapter_returned"}:
            raise HandOffError("Unsupported delivery observation.")
        # Keep validation and insertion together so history cleanup cannot remove
        # the referenced brief between them. Named parameters make the mapping explicit.
        with self.db.lock(), self.db.connect() as connection:
            row = connection.execute(
                "SELECT text_sha256 FROM briefs WHERE brief_id=?", (brief_id,)
            ).fetchone()
            if row is None:
                raise NotFound("Unknown brief.")
            if row["text_sha256"] != text_hash:
                raise SaveConflict("Delivery text does not match the prepared artifact.")
            observation = {
                "delivery_id": new_id("delivery"),
                "brief_id": brief_id,
                "event": event,
                "text_sha256": text_hash,
                "created_at": now(),
            }
            connection.execute(
                "INSERT INTO deliveries (delivery_id,brief_id,event,text_sha256,created_at) "
                "VALUES (:delivery_id,:brief_id,:event,:text_sha256,:created_at)",
                observation,
            )
        return observation

    def bind_session(self, session_id: str, reset: bool = False) -> dict[str, Any]:
        """Associate the active task with a host conversation, rejecting another owner.

        session_id labels the conversation; it does not contain its transcript.
        reset starts a new context number for the same conversation. First binding
        also increases that number, so earlier unbound briefs do not count as
        guidance prepared for the newly bound context. Task history stays intact.
        """
        if not session_id or len(session_id) > 512:
            raise HandOffError("A bounded host session ID is required.")
        with self.db.lock():
            task = self.task()
            if task["session_id"] not in {None, session_id}:
                raise SessionConflict(
                    "A different host session owns this task. Use explicit task rebind or Markdown export.",
                    {"session_id": task["session_id"]},
                )
            if reset or task["session_id"] is None:
                # Old briefs stay saved; review counts only the new context number
                # when assessing current guidance coverage.
                task["context_generation"] += 1
            task["session_id"] = session_id
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE tasks SET payload=? WHERE task_id=?", (canonical(task), task["task_id"])
                )
            return task

    def rebind_session(self, session_id: str) -> dict[str, Any]:
        """Transfer the task to another conversation and start a new guidance context.

        Preserve the task ID, original baseline and first brief. New preparation
        records use the increased context number rather than inheriting old coverage.
        """
        if not session_id or len(session_id) > 512:
            raise HandOffError("A bounded host session ID is required.")
        with self.db.lock():
            task = self.task()
            task.update(session_id=session_id, context_generation=task["context_generation"] + 1)
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE tasks SET payload=? WHERE task_id=?", (canonical(task), task["task_id"])
                )
            return task

    def mark_pending(
        self, event: str, event_id: str | None = None, paths: list[str] | None = None
    ) -> dict[str, Any]:
        """Record host activity and return duplicate/review_pending flags.

        event_id, when available, deduplicates within one task and context generation.
        paths is advisory metadata; only a later capture establishes changed files.
        """
        with self.db.lock():
            task = self.task()
            with self.db.connect() as connection:
                if event_id:
                    row = connection.execute(
                        "SELECT observation_id FROM observations WHERE task_id=? AND context_generation=? AND event_id=?",
                        (task["task_id"], task["context_generation"], event_id),
                    ).fetchone()
                    if row:
                        return {"duplicate": True, "review_pending": True}
                observation = {"event": event, "paths": paths or [], "created_at": now()}
                connection.execute(
                    "INSERT INTO observations VALUES (?,?,?,?,?)",
                    (
                        new_id("observation"),
                        task["task_id"],
                        task["context_generation"],
                        event_id,
                        canonical(observation),
                    ),
                )
                task["review_pending"] = True
                connection.execute(
                    "UPDATE tasks SET payload=? WHERE task_id=?", (canonical(task), task["task_id"])
                )
            return {"duplicate": False, "review_pending": True}

    def review_task(self, task_id: str | None = None) -> dict[str, Any]:
        """Capture current inputs and save a review, or return a closed task's final one.

        _review() calculates the report. This method owns capture and persistence;
        returning a closed review does not reassess files edited after closure.
        """
        with self.db.lock():
            task = self.task(task_id)
            if task["state"] == "closed":
                return task["final_review"]
            self._assert_active_branch(task)
            current = self.workspace.capture(task=task)
            config, decisions = self.workspace.collection(current)
            review = self._review(task, current, config, decisions)
            with self.db.connect() as connection:
                self.workspace.save_capture(connection, current, decisions)
                task["review_pending"] = False
                task["last_review"] = review
                connection.execute(
                    "UPDATE tasks SET payload=? WHERE task_id=?", (canonical(task), task["task_id"])
                )
            return review

    def _review(
        self,
        task: dict[str, Any],
        current: dict[str, Any],
        config: ProjectConfig,
        decisions: DecisionSet,
    ) -> dict[str, Any]:
        """Assemble a review of file changes, guidance and saved check results.

        The caller supplies the task and current snapshot, with config and decisions
        read from that same capture. Compare it with the task-start baseline and
        inspect saved briefs/runs. This method does not capture new files, execute
        checks or save the review; review_task() or close_task() saves the result.

        Keep guidance, delivery and verification findings separate: including a
        rule in a brief does not prove delivery or correct behavior, and an old
        passing check does not necessarily verify the current inputs.
        """
        # 1. Retrieve the starting inventory and find actual changed paths.
        # Git commits do not reset this comparison, and declared scope does not
        # restrict it: files changed outside the original paths are included too.
        baseline = self.workspace.snapshot(task["baseline_snapshot_id"])
        changed = changed_paths(baseline, current)
        # Briefs are returned in sequence order, with recorded delivery states.
        briefs = self.briefs(task["task_id"])
        # Initial guidance means exact decision versions in the FIRST saved brief.
        # No brief means no recorded initial guidance.
        initial = briefs[0]["receipt"]["decision_versions"] if briefs else []
        # Current guidance combines versions from ALL briefs whose context number
        # matches the task's current number, not just the latest brief. A later
        # brief can cover a current need without changing what the first one lacked.
        context = [
            version
            for brief in briefs
            if brief["receipt"]["context_generation"] == task["context_generation"]
            for version in brief["receipt"]["decision_versions"]
        ]
        # Rebuild the starting decision model from the task's saved data. Keep it
        # alongside current decisions so deleting/narrowing a rule cannot erase
        # an obligation that applied at task start.
        baseline_decisions = DecisionSet.model_validate(task["baseline_decisions"])
        # 2. Check starting rules against the first brief, and current rules against
        # current-context briefs. Also report added/removed/changed decision documents.
        findings = review_coverage(
            changed,
            baseline_decisions,
            decisions,
            initial,
            context,
        )
        # 3. Report changes to capture settings (exclusions and size/count limits).
        # A newly excluded path is unobserved, not necessarily deleted or unchanged.
        if baseline["capture_policy_digest"] != current["capture_policy_digest"]:
            findings["policy_changed"].append(
                {"change": "capture_policy_changed", "unobserved": current["unobserved"]}
            )

        def configuration_hash(snapshot: dict[str, Any]) -> str | None:
            """Find the captured configuration file's hash, or None if absent."""
            return next(
                (
                    entry["sha256"]
                    for entry in snapshot["files"]
                    if entry["path"] == ".handoff/config.toml"
                ),
                None,
            )

        # Compare the whole project configuration file too. Different hashes
        # include formatting edits; None on one side means it was added or removed.
        if configuration_hash(baseline) != configuration_hash(current):
            findings["policy_changed"].append(
                {
                    "change": "configuration_changed",
                    "path": ".handoff/config.toml",
                    "baseline_sha256": configuration_hash(baseline),
                    "current_sha256": configuration_hash(current),
                }
            )
        # 4. List current-context briefs without a recorded adapter return to the
        # host. Prepared/exported text may have been shared manually; we simply
        # lack that return record. Even a recorded return cannot prove understanding.
        findings["delivery_unconfirmed"] = [
            {"brief_id": brief["brief_id"], "state": brief["delivery_state"]}
            for brief in briefs
            if brief["receipt"]["context_generation"] == task["context_generation"]
            and brief["delivery_state"] != "adapter_returned"
        ]
        # 5. Collect decisions applying to actual changed files so we can identify
        # their required checks. Unlike review_coverage(), this includes decisions
        # even when their guidance is fully covered: they still need verification.
        # * combines starting/current records; any() needs just one path match.
        # Keep starting requirements even if their decision was later removed.
        relevant = [
            item
            for item in (*baseline_decisions.effective, *decisions.effective)
            if any(matches_scope(item, path) for path in changed)
        ]
        # Read check names from those decisions, remove duplicates, then sort.
        # relevant holds decision objects; checks holds names such as preserve-leading-zeros.
        checks = sorted({name for item in relevant for name in item.checks})
        # Read this task's saved run JSON and add a current freshness assessment.
        # decorate_run() compares captured inputs, decision versions and execution
        # definitions. It does not rerun tests or change their recorded verdicts.
        runs = [
            self._checks.decorate_run(json.loads(row["payload"]), current, config, decisions)
            for row in self.db.rows(
                "SELECT payload FROM check_runs WHERE task_id=? ORDER BY rowid", (task["task_id"],)
            )
        ]
        # 6. For each required check, look for at least one run of that check that
        # passed AND matches current inputs. If none exists, report missing current
        # verification. An old pass or unknown freshness is insufficient evidence;
        # this finding does not itself mean the current code is broken.
        findings["verification_unavailable"] = [
            {"check_id": check, "reason": "No passing result matches current recorded inputs."}
            for check in checks
            if not any(
                run["check_id"] == check
                and run["verdict"] == "passed"
                and run["freshness"] == "matches_recorded_inputs"
                for run in runs
            )
        ]
        # Preserve failed runs separately, including historical failures followed
        # by a current pass. Use freshness to distinguish their applicability now.
        findings["check_failed"] = [
            {
                "run_id": run["run_id"],
                "check_id": run["check_id"],
                "verdict": run["verdict"],
                "freshness": run["freshness"],
            }
            for run in runs
            if run.get("verdict") == "failed"
        ]
        # 7. Return the report, linking both snapshots, observed changes, findings
        # and assessed runs. The caller saves it. Changes identify differing files,
        # not which person or agent edited them.
        return {
            "task_id": task["task_id"],
            "baseline_snapshot_id": baseline["snapshot_id"],
            "snapshot_id": current["snapshot_id"],
            "snapshot_observation": current["metadata"],
            "changed_paths": changed,
            "unobserved": current["unobserved"],
            "findings": findings,
            "check_runs": runs,
            "observed_at": now(),
            "scope_basis": "Declared paths; changes are observed, not attributed to a particular editor.",
        }

    def close_task(self, task_id: str | None = None) -> dict[str, Any]:
        """Capture a final review and mark the task closed, even if findings remain.

        Pending checks must finish or be cancelled first. Closing preserves final
        contents and evidence; it does not certify correctness or make old runs fresh.
        """
        with self.db.lock():
            task = self.task(task_id)
            if task["state"] == "closed":
                return task
            if self.db.rows(
                "SELECT run_id FROM check_runs WHERE lifecycle IN ('queued','running')"
            ):
                raise CheckConflict(
                    "Finish or cancel the pending verifier before closing this task."
                )
            current = self.workspace.capture(task=task)
            config, decisions = self.workspace.collection(current)
            review = self._review(task, current, config, decisions)
            if self.checkout.state()["branch"] != task["baseline_branch"]:
                review["findings"]["policy_changed"].append(
                    {"change": "branch_changed_at_explicit_close"}
                )
            task.update(
                state="closed",
                closed_at=now(),
                final_snapshot_id=current["snapshot_id"],
                final_snapshot_observation=current["metadata"],
                final_review=review,
            )
            with self.db.connect() as connection:
                self.workspace.save_capture(connection, current, decisions)
                connection.execute(
                    "UPDATE tasks SET state='closed',payload=? WHERE task_id=?",
                    (canonical(task), task["task_id"]),
                )
            return task

    def doctor(self) -> dict[str, Any]:
        """Report current checkout, policy and local integration configuration."""
        from handoff.infrastructure.hook_definitions import Agent
        from handoff.infrastructure.integration import agent_configuration

        capture_policy = dict(DEFAULT_POLICY)
        manifest_path = self.state_dir / "integration-install.json"
        integration_status: dict[str, Any] = {
            "installed": False,
            "configured": False,
        }
        try:
            integration_manifest = (
                json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
            )
            integration_status["installed"] = bool(integration_manifest.get("installed", False))
            settings_input = read_regular(self.root, ".claude/settings.local.json", 1_048_576)
            settings = json.loads(settings_input[0]) if settings_input else {}
            owned = integration_manifest.get("owned", [])
            integration_status["configured"] = bool(owned) and all(
                item["entry"] in settings.get("hooks", {}).get(item["event"], []) for item in owned
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError, HandOffError):
            integration_status["configuration_error"] = (
                "Inspect local integration metadata and Claude settings; they could not be validated."
            )
        try:
            snapshot = self.workspace.capture("brief_inputs")
            capture_policy = snapshot["capture_policy"]
            config, decisions = self.workspace.collection(snapshot)
            status: dict[str, Any] = {
                "valid": True,
                "decisions": len(decisions.records),
                "checks": {
                    key: value.model_dump(mode="json") for key, value in config.checks.items()
                },
                "budget": config.brief.max_utf8_bytes,
            }
        except HandOffError as exc:
            status = {"valid": False, "error": exc.as_dict()}
        return {
            "root": str(self.root),
            "checkout_id": self.checkout.identity,
            "state_dir": str(self.state_dir),
            "git": self.checkout.state(),
            "configuration": status,
            "search_backend": "scope matching and literal lexical ranking",
            "active_task": self.active_task(),
            "capture_policy": capture_policy,
            "integration": integration_status,
            "agents": {agent.value: agent_configuration(self.checkout, agent) for agent in Agent},
            "privacy": "No telemetry or model calls. Local captures may contain source; exclusions are inspectable and are not secret detection.",
        }

    def inspect_check(self, check_id: str) -> dict[str, Any]:
        """Describe the current check definition without approving or executing it."""
        return self._checks.inspect_check(check_id)

    def trust_check(self, check_id: str) -> dict[str, Any]:
        """Approve the exact current execution definition in this checkout's local state."""
        return self._checks.trust_check(check_id)

    def create_check_run(
        self, check_id: str, task_id: str | None = None, request_id: str | None = None
    ) -> dict[str, Any]:
        """Reserve captured inputs and a queued run; do not execute the check yet."""
        return self._checks.create_check_run(check_id, task_id, request_id)

    def execute_check_run(self, run_id: str, cancel_event: Any = None) -> dict[str, Any]:
        """Delegate execution of an existing queued run and save its outcome."""
        return self._checks.execute_check_run(run_id, cancel_event)

    def check_run(self, run_id: str) -> dict[str, Any]:
        """Retrieve a saved result and assess freshness without rerunning the check."""
        return self._checks.check_run(run_id)

    def create_proposal(
        self, candidate: str, source_refs: list[str] | None = None
    ) -> dict[str, Any]:
        """Save a validated private draft without writing a shared decision document."""
        return self._proposals.create_proposal(candidate, source_refs)

    def proposals(self) -> list[dict[str, Any]]:
        """List local draft and publication records, independently of shared decisions."""
        return self._proposals.proposals()

    def publish_proposal(
        self, proposal_id: str, expected_hash: str | None = None, request_id: str | None = None
    ) -> dict[str, Any]:
        """Write a draft into the project with conflict checks; do not make a Git commit."""
        return self._proposals.publish_proposal(proposal_id, expected_hash, request_id)
