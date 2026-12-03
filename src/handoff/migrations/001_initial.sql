-- Initial SQLite schema, applied by infrastructure/database.py on fresh storage.
-- Captured file bytes live in objects/; these tables retain their inventories and links.
-- Retained versions are historical evidence; only current pointers are rebuilt.
-- Joined/filterable fields stay in columns; payload retains structured record details.
CREATE TABLE decision_versions (
 decision_id TEXT NOT NULL, document_sha256 TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(decision_id, document_sha256)
);
CREATE TABLE current_decisions (
 decision_id TEXT PRIMARY KEY, document_sha256 TEXT NOT NULL, generation TEXT NOT NULL,
 FOREIGN KEY(decision_id, document_sha256) REFERENCES decision_versions(decision_id, document_sha256)
);
-- Manifests reference immutable objects stored outside SQLite.
CREATE TABLE snapshots (snapshot_id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL);
-- Full task details live in payload; dedicated columns support lookups and constraints.
CREATE TABLE tasks (
 task_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('active','closed')),
 description TEXT NOT NULL, baseline_snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id),
 request_id TEXT NOT NULL, request_hash TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX one_active_task ON tasks(state) WHERE state='active';
-- Brief text and version links preserve what was prepared in each context generation.
CREATE TABLE briefs (
 brief_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
 snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id), sequence INTEGER NOT NULL,
 context_generation INTEGER NOT NULL, text TEXT NOT NULL, text_sha256 TEXT NOT NULL,
 payload TEXT NOT NULL, UNIQUE(task_id, sequence)
);
CREATE TABLE brief_decisions (
 brief_id TEXT NOT NULL REFERENCES briefs(brief_id), decision_id TEXT NOT NULL,
 document_sha256 TEXT NOT NULL, PRIMARY KEY(brief_id, decision_id, document_sha256),
 FOREIGN KEY(decision_id, document_sha256) REFERENCES decision_versions(decision_id, document_sha256)
);
-- Preparation and delivery are separate observations, never proof of comprehension.
CREATE TABLE deliveries (
 delivery_id TEXT PRIMARY KEY, brief_id TEXT NOT NULL REFERENCES briefs(brief_id),
 event TEXT NOT NULL, text_sha256 TEXT NOT NULL, created_at TEXT NOT NULL
);
-- Lifecycle tracks execution; verdict and calculated freshness answer different questions.
CREATE TABLE check_runs (
 run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id), check_id TEXT NOT NULL,
 lifecycle TEXT NOT NULL CHECK(lifecycle IN ('queued','running','finished','interrupted')),
 verdict TEXT, snapshot_id TEXT NOT NULL REFERENCES snapshots(snapshot_id),
 execution_fingerprint TEXT NOT NULL, request_id TEXT NOT NULL, request_hash TEXT NOT NULL,
 payload TEXT NOT NULL
);
-- The constant key makes this limit apply across all tasks and check names.
CREATE UNIQUE INDEX one_pending_check ON check_runs((1)) WHERE lifecycle IN ('queued','running');
CREATE TABLE proposals (
 proposal_id TEXT PRIMARY KEY, status TEXT NOT NULL, candidate_sha256 TEXT NOT NULL,
 publish_request_id TEXT, publish_request_hash TEXT, target_path TEXT, published_hash TEXT,
 payload TEXT NOT NULL
);
-- Trust belongs to an exact local execution definition, not just a shared check ID.
CREATE TABLE local_trust (
 check_id TEXT NOT NULL, execution_fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(check_id, execution_fingerprint)
);
-- Persist retry identity so a lost response cannot duplicate committed mutations.
-- Operation scopes the ID; request_hash rejects reuse with different input.
CREATE TABLE requests (
 operation TEXT NOT NULL, request_id TEXT NOT NULL, request_hash TEXT NOT NULL,
 resource_id TEXT NOT NULL, PRIMARY KEY(operation, request_id)
);
-- Event IDs deduplicate host retries within one context. NULL permits distinct local events.
CREATE TABLE observations (
 observation_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
 context_generation INTEGER NOT NULL, event_id TEXT, payload TEXT NOT NULL,
 UNIQUE(task_id, context_generation, event_id)
);
CREATE TABLE settings (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
