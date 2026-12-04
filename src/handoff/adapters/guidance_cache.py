"""Remember the decision wording already delivered to each agent conversation."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from platformdirs import user_cache_path

from handoff.application.agent_guidance import Guidance

MAX_RECEIPTS = 4096
# Rule keys are 32-byte digests, so neither bookkeeping key can collide with a rule.
_CATALOG = b"catalog"
_OVERFLOW = b"overflow"


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _overflow_version(
    guidance: Guidance, versions: dict[str, tuple[bytes, bytes]], known: dict[bytes, bytes]
) -> bytes:
    """Identify the matched revisions, their delivery state and the available budget."""
    notice = hashlib.sha256(json.dumps([guidance.budget, guidance.provider]).encode())
    for topic, version in versions.values():
        notice.update(topic + version + known.get(topic, bytes(32)))
    return notice.digest()


def _pending_context(db: sqlite3.Connection, session: bytes, guidance: Guidance) -> str:
    known = dict(
        db.execute("SELECT topic, version FROM rule_receipts WHERE session = ?", (session,))
    )
    updates: list[tuple[bytes, bytes, bytes]] = []
    removed: set[bytes] = set()
    if guidance.snapshot_id:
        generation = _digest(guidance.snapshot_id)
        if known.get(_CATALOG) != generation:
            # Retiring a decision must also retire its receipt. A Git rollback can
            # make that decision current again after the agent saw its replacement.
            if known:
                active = {_digest(decision_id) for decision_id in guidance.effective_ids}
                # A compact source pointer describes one catalog. A replacement
                # or rollback can make the earlier pointer relevant again.
                removed = known.keys() - active - {_CATALOG}
                known.pop(_OVERFLOW, None)
            updates.append((session, _CATALOG, generation))

    pending = []
    versions = {}
    for rule in guidance.rules:
        topic = _digest(rule.id)
        version = _digest(rule.block)
        versions[rule.id] = topic, version
        if known.get(topic) != version:
            pending.append(rule)

    context = ""
    repeated = _OVERFLOW in known and known[_OVERFLOW] == _overflow_version(
        guidance, versions, known
    )
    if pending and not repeated:
        rendered = guidance.render(tuple(pending))
        context = rendered.text
        if context:
            for rule in pending:
                topic, version = versions[rule.id]
                if rule.id in rendered.included_ids:
                    known[topic] = version
                    updates.append((session, topic, version))
                elif topic in known:
                    del known[topic]
                    removed.add(topic)
            if rendered.referenced_ids or rendered.omitted_ids:
                # Only this exact match is quiet. A narrower edit can still have
                # room for a rule that was referenced or missing in this response.
                updates.append((session, _OVERFLOW, _overflow_version(guidance, versions, known)))

    if removed:
        db.executemany(
            "DELETE FROM rule_receipts WHERE session = ? AND topic = ?",
            ((session, topic) for topic in removed),
        )
    if updates:
        db.executemany("INSERT OR REPLACE INTO rule_receipts VALUES (?, ?, ?)", updates)
        db.execute(
            "DELETE FROM rule_receipts WHERE rowid IN "
            "(SELECT rowid FROM rule_receipts ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
            (MAX_RECEIPTS,),
        )
    return context


@contextmanager
def delivery_context(
    root: Path, provider: str, session: str, guidance: Guidance, *, restart: bool
) -> Iterator[str]:
    """Yield model context and commit its private hash receipts after the caller flushes it."""
    if not session or not (guidance.rules or restart):
        yield guidance.context
        return

    db = None
    context = None
    try:
        directory = user_cache_path("HandOff", appauthor=False) / "hooks"
        file = directory / "receipts.sqlite3"
        if not directory.resolve().is_relative_to(root) and (guidance.rules or file.is_file()):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            db = sqlite3.connect(file, timeout=0.1)
            db.execute("BEGIN IMMEDIATE")
            # Older versions recorded whole messages in a separate table. Their
            # receipts cannot establish which individual rules a session received.
            db.execute(
                "CREATE TABLE IF NOT EXISTS rule_receipts "
                "(session BLOB, topic BLOB, version BLOB, PRIMARY KEY(session, topic))"
            )
            key = _digest(json.dumps([str(root), provider, session]))
            if restart:
                db.execute("DELETE FROM rule_receipts WHERE session = ?", (key,))
            context = _pending_context(db, key, guidance) if guidance.rules else ""
    except (OSError, sqlite3.Error):
        if db is not None:
            db.close()
            db = None

    try:
        # A missing, busy or unwritable cache can only repeat guidance.
        yield guidance.context if context is None else context
        if db is not None:
            with suppress(sqlite3.Error):
                db.commit()
    finally:
        if db is not None:
            db.close()
