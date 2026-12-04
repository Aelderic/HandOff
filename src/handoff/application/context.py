"""Connect one Git working copy to its captured files and local HandOff history.

platformdirs chooses the operating system's conventional private data location.
Git registration identifies the checkout; SQLite retains records, while ObjectStore
retains file bytes. Domain models validate decisions and settings read from those
saved bytes, so callers do not accidentally mix different versions of live files.
"""

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from platformdirs import user_data_path

from handoff.domain.decisions import resolve_decisions
from handoff.domain.errors import (
    ConfigError,
    NotFound,
    SaveConflict,
    UnsupportedInput,
    WorkspaceChanged,
)
from handoff.domain.models import (
    DecisionSet,
    ProjectConfig,
)
from handoff.infrastructure.common import canonical, digest, fingerprint
from handoff.infrastructure.database import Database
from handoff.infrastructure.documents import parse_config, parse_decision
from handoff.infrastructure.git import Checkout, register
from handoff.infrastructure.snapshots import (
    DEFAULT_POLICY,
    ObjectStore,
    capture_snapshot,
    read_regular,
)


def new_id(prefix: str) -> str:
    """Give a task, brief or run a random ID such as task_<uuid>, not a content hash."""
    return f"{prefix}_{uuid.uuid4().hex}"


def versions(decisions: DecisionSet) -> list[dict[str, str]]:
    """List effective decision IDs with hashes of their complete source documents."""
    return [
        {"decision_id": item.id, "document_sha256": item.document_sha256}
        for item in decisions.effective
    ]


class ObservationObjects(ObjectStore):
    """Hold observed bytes in memory without retaining project history."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def put(self, raw: bytes) -> str:
        key = digest(raw)
        self.values[key] = raw
        return key

    def get(self, key: str) -> bytes:
        return self.values[key]


def default_state_dir(checkout: Checkout) -> Path:
    """Locate checkout-specific preferences and history without creating storage."""
    return user_data_path("HandOff", appauthor=False) / "checkouts" / checkout.identity


def capture_inputs(
    checkout: Checkout,
    state_dir: Path,
    objects: ObjectStore,
    *,
    kind: str,
    baseline_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Capture eligible files under the same local policy for every interface."""
    # Read configuration to discover decision directories before scanning.
    # The 64 KiB limit bounds this settings input; it is not a brief-text limit.
    config_item = read_regular(checkout.root, ".handoff/config.toml", 65536)
    config = parse_config(config_item[0]) if config_item else ProjectConfig()
    # Copy the mapping and replace its exclusion list below; never mutate the
    # module-wide defaults shared by other captures in this process.
    policy = dict(DEFAULT_POLICY)
    local_policy = state_dir / "capture-policy.json"
    if local_policy.exists():
        try:
            raw_policy = local_policy.read_bytes()
            if len(raw_policy) > 65536:
                raise ValueError("Capture preferences exceed 64 KiB.")
            custom = json.loads(raw_policy)
        except (OSError, ValueError) as exc:
            raise ConfigError("Local capture-policy.json must be a bounded JSON object.") from exc
        # Limit the local override to at most 1,000 positive exclusion patterns.
        # Reject negation/comments and control characters rather than allowing
        # local preferences to undo built-in exclusions or change other limits.
        if (
            not isinstance(custom, dict)
            or set(custom) != {"exclude_patterns"}
            or not isinstance(custom["exclude_patterns"], list)
            or len(custom["exclude_patterns"]) > 1000
            or not all(
                isinstance(x, str)
                and bool(x)
                and x == x.strip()
                and not x.startswith(("!", "#"))
                and all(ord(char) >= 32 and ord(char) != 127 for char in x)
                for x in custom["exclude_patterns"]
            )
        ):
            raise ConfigError(
                "Local capture-policy.json accepts only additional positive exclude_patterns."
            )
        # Local preferences may hide more files, but cannot undo built-in exclusions.
        policy["exclude_patterns"] = [*policy["exclude_patterns"], *custom["exclude_patterns"]]
    if state_dir.is_relative_to(checkout.root):
        # Never capture HandOff's own database/objects as project inputs.
        policy["exclude_patterns"] = [
            *policy["exclude_patterns"],
            f"{state_dir.relative_to(checkout.root).as_posix()}/**",
        ]
    # Infrastructure scans files and retains bytes; this method supplies the
    # project settings, local exclusions and any baseline paths to revisit.
    snapshot = capture_snapshot(
        checkout,
        objects,
        kind=kind,
        policy=policy,
        baseline_paths=baseline_paths,
        decision_dirs=config.decision_dirs,
    )
    # next(..., None) finds the optional manifest entry without reading live
    # configuration again; its digest identifies the exact captured version.
    captured_config = next(
        (item for item in snapshot["files"] if item["path"] == ".handoff/config.toml"), None
    )
    if config_item and captured_config is None:
        raise UnsupportedInput(
            "The project configuration exists outside the declared capture boundary. Include it before preparing guidance."
        )
    if kind == "brief_inputs":
        # Directory discovery preceded capture. Reject a concurrent config change
        # that could make this bounded scan omit a newly configured decision folder.
        captured = (
            parse_config(objects.get(captured_config["sha256"]))
            if captured_config
            else ProjectConfig()
        )
        if captured.decision_dirs != config.decision_dirs:
            raise WorkspaceChanged(
                "Decision directories changed while capturing brief inputs; retry preparation."
            )
    return snapshot


def decision_collection(
    snapshot: dict[str, Any], objects: ObjectStore
) -> tuple[ProjectConfig, DecisionSet]:
    """Resolve effective decisions against the configuration from the same observation."""
    entries = {item["path"]: item for item in snapshot["files"]}
    config_entry = entries.get(".handoff/config.toml")
    config = parse_config(objects.get(config_entry["sha256"])) if config_entry else ProjectConfig()
    records = []
    # Parse only decision Markdown under configured directories. Resolution
    # validates replacement links and check names before exposing guidance.
    for path, entry in sorted(entries.items()):
        if path.endswith(".md") and any(
            path.startswith(f"{directory}/") for directory in config.decision_dirs
        ):
            records.append(parse_decision(path, objects.get(entry["sha256"])))
    return config, resolve_decisions(records, checks=config.checks)


class Workspace:
    """Share checkout, database and saved-file access across application actions."""

    def __init__(self, root: Path, state_dir: Path | None = None):
        """Resolve a directory inside Git and open its dedicated private storage.

        An omitted state_dir uses the platform default, keyed by checkout identity.
        An explicit directory cannot belong to another checkout or contain the project.
        """
        self.checkout = register(root)
        self.root = self.checkout.root
        self.state_dir = (state_dir or default_state_dir(self.checkout)).resolve()
        if self.root.is_relative_to(self.state_dir):
            raise SaveConflict(
                "Private storage cannot be the checkout root or one of its parents. Choose a dedicated directory."
            )
        self.db = Database(self.state_dir)
        # An explicit storage override must still preserve checkout isolation.
        # Otherwise one clone could appear to own another clone's tasks or trust.
        with self.db.lock(), self.db.connect() as connection:
            saved = connection.execute(
                "SELECT payload FROM settings WHERE key='checkout_identity'"
            ).fetchone()
            if saved and json.loads(saved["payload"])["identity"] != self.checkout.identity:
                raise SaveConflict(
                    "This state directory belongs to a different checkout. Choose separate local storage."
                )
            connection.execute(
                "INSERT OR IGNORE INTO settings VALUES ('checkout_identity',?)",
                (canonical({"identity": self.checkout.identity, "root": str(self.root)}),),
            )
        self.objects = ObjectStore(self.state_dir / "objects")
        # A process-held lease lets recovery identify abandoned verifier runs.
        self.owner_lease = self.db.owner_lease()

    def capture(
        self,
        kind: str = "project",
        task: dict[str, Any] | None = None,
        *,
        objects: ObjectStore | None = None,
    ) -> dict[str, Any]:
        """Save current file bytes and return an inventory pointing to those copies.

        kind selects full project inputs or bounded brief_inputs. Supplying a task
        revisits its baseline paths even if new Git ignore rules would hide them.
        Invalid policy, unsupported files, or unstable input raise explicit errors;
        the caller saves the inventory in SQLite with its task, brief or run.
        """
        # UI observations can supply transient objects without changing the
        # normal retained-capture behavior used by task/evidence operations.
        captured_objects = self.objects if objects is None else objects
        baseline = self.snapshot(task["baseline_snapshot_id"]) if task else None
        return capture_inputs(
            self.checkout,
            self.state_dir,
            captured_objects,
            kind=kind,
            baseline_paths=[entry["path"] for entry in baseline["files"]] if baseline else None,
        )

    def collection(
        self, snapshot: dict[str, Any], *, objects: ObjectStore | None = None
    ) -> tuple[ProjectConfig, DecisionSet]:
        """Return validated configuration and resolved decisions for one manifest.

        File content comes exclusively from the object store, never the live tree
        or an older index. A missing configuration uses the documented defaults.
        """
        captured_objects = self.objects if objects is None else objects
        return decision_collection(snapshot, captured_objects)

    @staticmethod
    def save_capture(
        connection: sqlite3.Connection, snapshot: dict[str, Any], decisions: DecisionSet
    ) -> None:
        """Save the inventory and decision versions using the caller's transaction.

        capture() already retained file bytes in objects/. This saves the database
        references, together with whichever task, brief or run the caller creates.
        """
        # INSERT OR IGNORE deduplicates exact versions without rewriting the
        # observation first retained for content that appears in later captures.
        connection.execute(
            "INSERT OR IGNORE INTO snapshots VALUES (?,?,?)",
            (snapshot["snapshot_id"], snapshot["kind"], canonical(snapshot)),
        )
        for item in decisions.records:
            connection.execute(
                "INSERT OR IGNORE INTO decision_versions VALUES (?,?,?)",
                (item.id, item.document_sha256, item.model_dump_json()),
            )

    def snapshot(self, snapshot_id: str) -> dict[str, Any]:
        """Retrieve a saved snapshot inventory by ID, or raise NotFound.

        Later tasks, briefs and runs store their own capture observations so a
        reused content digest does not reuse an earlier HEAD or capture time.
        """
        rows = self.db.rows("SELECT payload FROM snapshots WHERE snapshot_id=?", (snapshot_id,))
        if not rows:
            raise NotFound("Unknown snapshot.")
        return json.loads(rows[0]["payload"])

    def request(self, operation: str, request_id: str, body: dict[str, Any]) -> str | None:
        """Return a prior resource ID, or None for a previously unseen request.

        The operation and request_id identify the attempt; the body fingerprint
        detects changed input and raises SaveConflict. Mutating callers hold the
        checkout lock across this lookup and the eventual save_request call.
        """
        rows = self.db.rows(
            "SELECT * FROM requests WHERE operation=? AND request_id=?", (operation, request_id)
        )
        if not rows:
            return None
        if rows[0]["request_hash"] != fingerprint(body):
            raise SaveConflict("This request ID was already used with different input.")
        return str(rows[0]["resource_id"])

    @staticmethod
    def save_request(
        connection: sqlite3.Connection,
        operation: str,
        request_id: str,
        body: dict[str, Any],
        resource: str,
    ) -> None:
        """Remember which resource this request created, so retries can return it.

        The caller saves this mapping and the resource in one transaction. Reusing
        the ID with different inputs is detected by request() through the hash.
        """
        connection.execute(
            "INSERT INTO requests VALUES (?,?,?,?)",
            (operation, request_id, fingerprint(body), resource),
        )
