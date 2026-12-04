"""Suppress repeated guidance in one agent conversation using a bounded private cache."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from platformdirs import user_cache_path

MAX_RECEIPTS = 4096


@contextmanager
def delivery_needed(
    root: Path, provider: str, session: str, context: str, *, restart: bool
) -> Iterator[bool]:
    """Remember only hashes, and only after the caller successfully writes its response.

    SQLite serializes concurrent hooks. A locked or unavailable cache allows advice
    to repeat so its availability never determines a native permission decision.
    """
    if not session or not (context or restart):
        yield True
        return

    db = None
    needed = True
    try:
        directory = user_cache_path("HandOff", appauthor=False) / "hooks"
        file = directory / "receipts.sqlite3"
        if not directory.resolve().is_relative_to(root) and (context or file.is_file()):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            db = sqlite3.connect(file, timeout=0.1)
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS seen "
                "(session BLOB, context BLOB, UNIQUE(session, context))"
            )
            key = hashlib.sha256(json.dumps([str(root), provider, session]).encode()).digest()
            if restart:
                # /clear and compaction may keep the session ID but drop its context.
                db.execute("DELETE FROM seen WHERE session = ?", (key,))
            if context:
                content = hashlib.sha256(context.encode()).digest()
                inserted = db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (key, content))
                needed = inserted.rowcount > 0
                if needed:
                    db.execute(
                        "DELETE FROM seen WHERE rowid IN "
                        "(SELECT rowid FROM seen ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                        (MAX_RECEIPTS,),
                    )
    except (OSError, sqlite3.Error):
        if db is not None:
            db.close()
            db = None
        needed = True

    try:
        yield needed
        if db is not None:
            with suppress(sqlite3.Error):
                db.commit()
    finally:
        if db is not None:
            db.close()
