"""Database safety: a quick integrity check at start-up and consistent daily backups with rotation.

Backups use SQLite's online backup API, so each one is a complete, consistent copy even while JARVIS is writing
(copying jarvis.db by hand while it runs can miss the write-ahead journal). Restoring is the user's decision: quit
JARVIS, move jarvis.db, jarvis.db-wal and jarvis.db-shm out of the data folder, and copy a backup in as jarvis.db.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis.memory.store import Store

log = logging.getLogger(__name__)
PREFIX = "jarvis-"


def quick_check(store: "Store") -> str:
    """'ok', or SQLite's description of the damage (never raises)."""
    if store.path == ":memory:":
        return "ok"
    try:
        with store._lock:
            rows = store.conn.execute("PRAGMA quick_check(5)").fetchall()
        msg = "; ".join(str(r[0]) for r in rows)
        return "ok" if msg == "ok" else msg[:500]
    except sqlite3.DatabaseError as e:
        return str(e)[:500]


def backup_dir(store: "Store") -> Path:
    return Path(store.path).resolve().parent.parent / "backups" / "db"


def backup(store: "Store", folder: Path | None = None, keep: int = 7) -> Path | None:
    """Write a consistent copy of the database and keep the newest ``keep`` copies. Refuses to back up a damaged
    database (it would push good backups out of the rotation)."""
    if store.path == ":memory:":
        return None
    state = quick_check(store)
    if state != "ok":
        raise RuntimeError(f"not backing up a damaged database: {state}")
    folder = Path(folder or backup_dir(store))
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{PREFIX}{time.strftime('%Y%m%d-%H%M%S')}.db"
    target = sqlite3.connect(dest)
    try:
        with store._lock:
            store.conn.backup(target)
        ok = target.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    finally:
        target.close()
    if not ok:
        dest.unlink(missing_ok=True)
        raise RuntimeError("the backup copy failed its integrity check")
    for old in sorted(folder.glob(f"{PREFIX}*.db"))[:-max(1, keep)]:
        old.unlink(missing_ok=True)
    return dest


def latest_backup(store: "Store") -> Path | None:
    files = sorted(backup_dir(store).glob(f"{PREFIX}*.db"))
    return files[-1] if files else None
