"""Keep decision drafts private until an explicit action writes a shared file.

Publication saves its intent before writing so a retry can recognize an earlier
successful write. It does not accept a decision on the team's behalf or commit Git.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from handoff.application.context import Workspace, new_id
from handoff.domain.decisions import resolve_decisions
from handoff.domain.errors import (
    HandOffError,
    InvalidDecisionSet,
    NotFound,
    SaveConflict,
)
from handoff.infrastructure.common import atomic_write, canonical, digest, fingerprint, now
from handoff.infrastructure.documents import parse_decision
from handoff.infrastructure.git import safe_path


class ProposalService:
    """Keep publication independent of interfaces through an injected index refresh."""

    def __init__(self, workspace: Workspace, refresh_index: Callable[[], dict[str, Any]]) -> None:
        """Use shared storage and a callback for rebuilding current decision pointers."""
        self.workspace = workspace
        self.refresh_index = refresh_index

    def create_proposal(
        self, candidate: str, source_refs: list[str] | None = None
    ) -> dict[str, Any]:
        """Validate and retain a private draft without changing shared project files."""
        document = parse_decision("proposal.md", candidate.encode())
        if document.status != "proposed":
            raise InvalidDecisionSet("Imported proposals must declare status: proposed.")
        proposal = {
            "proposal_id": new_id("proposal"),
            "status": "draft",
            "candidate": candidate,
            "candidate_sha256": document.document_sha256,
            "decision_id": document.id,
            "source_refs": source_refs or [],
            "created_at": now(),
        }
        with self.workspace.db.lock(), self.workspace.db.connect() as connection:
            # Retain exact draft bytes as evidence; shared decision files stay untouched.
            self.workspace.objects.put(candidate.encode())
            connection.execute(
                "INSERT INTO proposals (proposal_id,status,candidate_sha256,payload) VALUES (?,?,?,?)",
                (proposal["proposal_id"], "draft", document.document_sha256, canonical(proposal)),
            )
        return proposal

    def proposals(self) -> list[dict[str, Any]]:
        """Read all local drafts/publication records in insertion order."""
        return [
            json.loads(row["payload"])
            for row in self.workspace.db.rows("SELECT payload FROM proposals ORDER BY rowid")
        ]

    def publish_proposal(
        self, proposal_id: str, expected_hash: str | None = None, request_id: str | None = None
    ) -> dict[str, Any]:
        """Write a draft document into the checkout, then rebuild the current index.

        expected_hash guards replacement of the caller's last-seen document;
        None expects the destination to be absent.
        Saved publication intent lets a retry recognize bytes already written.
        Publishing does not commit Git changes or declare team acceptance.
        """
        request_id = request_id or uuid.uuid4().hex
        body = {"proposal_id": proposal_id, "expected_hash": expected_hash}
        with self.workspace.db.lock():
            prior = self.workspace.request("publish_proposal", request_id, body)
            rows = self.workspace.db.rows(
                "SELECT payload FROM proposals WHERE proposal_id=?", (proposal_id,)
            )
            if not rows:
                raise NotFound("Unknown proposal.")
            proposal = json.loads(rows[0]["payload"])
            if prior or proposal["status"] == "published":
                return proposal
            # A saved but unfinished publication belongs to its original request;
            # another request must not take over the file write silently.
            if proposal.get("publish_request_id") and (
                proposal["publish_request_id"] != request_id
                or proposal["publish_request_hash"] != fingerprint(body)
            ):
                raise SaveConflict(
                    "Publication is reserved for another request; inspect recovery information.",
                    proposal,
                )
            config, collection = self.workspace.collection(self.workspace.capture("brief_inputs"))
            target = (
                proposal.get("target_path")
                or f"{config.decision_dirs[0]}/{proposal['decision_id']}.md"
            )
            path = safe_path(self.workspace.root, target)
            document = parse_decision(target, proposal["candidate"].encode())
            # A proposal must not introduce an invalid shared replacement collection.
            resolve_decisions(
                [record for record in collection.records if record.path != target] + [document],
                checks=config.checks,
            )
            intended = proposal["candidate_sha256"]
            actual = digest(path.read_bytes()) if path.exists() else None
            recovering = bool(proposal.get("publish_request_id"))
            # During recovery the destination may already contain the intended
            # bytes. Otherwise it must still match the caller's expected version.
            if actual != expected_hash and not (recovering and actual == intended):
                raise SaveConflict(
                    "The destination differs from the expected original hash.",
                    {"path": target, "expected_hash": expected_hash, "actual_hash": actual},
                )
            # Save intent before file I/O so a retry can recognize a completed write.
            proposal.update(
                publish_request_id=request_id,
                publish_request_hash=fingerprint(body),
                target_path=target,
                published_hash=intended,
            )
            with self.workspace.db.connect() as connection:
                connection.execute(
                    "UPDATE proposals SET publish_request_id=?,publish_request_hash=?,target_path=?,published_hash=?,payload=? WHERE proposal_id=?",
                    (
                        request_id,
                        fingerprint(body),
                        target,
                        intended,
                        canonical(proposal),
                        proposal_id,
                    ),
                )
            if actual != intended:
                # Recheck immediately before replacing; unrelated editors cannot join our lock.
                current_hash = digest(path.read_bytes()) if path.exists() else None
                if current_hash != expected_hash:
                    raise SaveConflict(
                        "An external editor changed the destination while publishing.",
                        {"path": target},
                    )
                atomic_write(path, proposal["candidate"].encode(), 0o644)
            proposal.update(status="published", published_at=now(), index_refresh_pending=True)
            with self.workspace.db.connect() as connection:
                connection.execute(
                    "UPDATE proposals SET status='published',payload=? WHERE proposal_id=?",
                    (canonical(proposal), proposal_id),
                )
                self.workspace.save_request(
                    connection, "publish_proposal", request_id, body, proposal_id
                )
        # Shared files are the source of truth. Publication already succeeded, so
        # an index-refresh error is recorded separately rather than undoing the file.
        try:
            self.refresh_index()
            proposal["index_refresh_pending"] = False
        except HandOffError as exc:
            proposal["index_error"] = exc.as_dict()
        with self.workspace.db.connect() as connection:
            connection.execute(
                "UPDATE proposals SET payload=? WHERE proposal_id=?",
                (canonical(proposal), proposal_id),
            )
        return proposal
