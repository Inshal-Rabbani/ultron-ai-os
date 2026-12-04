"""Insight records: what the proactive scan found, its lifecycle and notification history."""
from __future__ import annotations

import hashlib
import json
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jarvis.memory.store import Store

LEVELS = {"info": 0, "attention": 1, "warning": 2}
CATEGORIES = {
    "projects": "Projects",
    "todos": "To-dos and schedule",
    "workflows": "Scheduled jobs and watchers",
    "operations": "Operations",
    "improvements": "Improvements",
    "skills": "Skills",
    "business": "Business",
    "trading": "Trading lab",
    "memory": "Memory",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS insights (
    key TEXT PRIMARY KEY, id TEXT NOT NULL, category TEXT NOT NULL, level TEXT NOT NULL, title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',        -- open | dismissed | snoozed | done | resolved
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, notified_at REAL, notified_level TEXT NOT NULL DEFAULT '',
    snooze_until REAL, closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_insights_status ON insights(status);
CREATE TABLE IF NOT EXISTS proactive_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL
);
"""


def insight(category: str, key: str, level: str, title: str, detail: str = "", evidence: str = "",
            action: dict | None = None) -> dict[str, Any]:
    """A detector result. ``key`` must be stable for the same underlying condition."""
    assert category in CATEGORIES and level in LEVELS, (category, level)
    return {"key": f"{category}:{key}", "category": category, "level": level, "title": title[:240],
            "detail": detail[:2000], "evidence": evidence[:2000], "action": action}


def short_id(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:6]


class InsightStore:
    def __init__(self, store: "Store"):
        self.store = store
        with store._lock:
            store.conn.executescript(SCHEMA)

    @staticmethod
    def _decode(r: dict) -> dict:
        r["action"] = json.loads(r["action"]) if r.get("action") else None
        return r

    def sync(self, found: list[dict], now: float | None = None, covered: set[str] | None = None) -> dict:
        """Store a scan's results. Open insights of the *covered* categories that weren't found again are
        resolved; a resolved or done insight that comes back is reopened as new. Returns counts."""
        now = now or time.time()
        seen, new, reopened = set(), 0, 0
        for f in found:
            if f["key"] in seen:
                continue
            seen.add(f["key"])
            act = json.dumps(f["action"]) if f.get("action") else ""
            row = self.store.query("SELECT status, snooze_until FROM insights WHERE key=?", (f["key"],))
            if not row:
                self.store.execute(
                    "INSERT INTO insights(key, id, category, level, title, detail, evidence, action, status, first_seen,"
                    " last_seen) VALUES (?,?,?,?,?,?,?,?,'open',?,?)",
                    (f["key"], short_id(f["key"]), f["category"], f["level"], f["title"], f["detail"], f["evidence"],
                     act, now, now))
                new += 1
                continue
            status = row[0]["status"]
            if status in ("resolved", "done"):
                status, reopened = "open", reopened + 1
                self.store.execute("UPDATE insights SET first_seen=?, notified_at=NULL, notified_level='', "
                                   "closed_at=NULL WHERE key=?", (now, f["key"]))
            elif status == "snoozed" and (row[0]["snooze_until"] or 0) <= now:
                status = "open"
            self.store.execute("UPDATE insights SET level=?, title=?, detail=?, evidence=?, action=?, status=?, "
                               "last_seen=? WHERE key=?",
                               (f["level"], f["title"], f["detail"], f["evidence"], act, status, now, f["key"]))
        resolved = 0
        cats = covered if covered is not None else set(CATEGORIES)
        for r in self.store.query("SELECT key, category FROM insights WHERE status IN ('open','snoozed','dismissed')"):
            if r["key"] not in seen and r["category"] in cats:
                self.store.execute("UPDATE insights SET status='resolved', closed_at=? WHERE key=?", (now, r["key"]))
                resolved += 1
        return {"found": len(seen), "new": new, "reopened": reopened, "resolved": resolved}

    def list(self, status: str | tuple = ("open",), category: str | None = None, limit: int = 200) -> list[dict]:
        statuses = (status,) if isinstance(status, str) else tuple(status)
        sql = f"SELECT * FROM insights WHERE status IN ({','.join('?' * len(statuses))})"
        args: list[Any] = list(statuses)
        if category:
            sql += " AND category=?"
            args.append(category)
        rows = [self._decode(r) for r in self.store.query(sql + " ORDER BY last_seen DESC LIMIT ?", (*args, limit))]
        rows.sort(key=lambda r: (-LEVELS[r["level"]], list(CATEGORIES).index(r["category"]), r["first_seen"]))
        return rows

    def get(self, ref: str) -> dict | None:
        rows = self.store.query("SELECT * FROM insights WHERE id=? OR key=? ORDER BY last_seen DESC LIMIT 1",
                                (ref.strip().lower(), ref.strip()))
        return self._decode(rows[0]) if rows else None

    def set_status(self, key: str, status: str, snooze_until: float | None = None) -> None:
        closed = time.time() if status in ("dismissed", "done") else None
        self.store.execute("UPDATE insights SET status=?, snooze_until=?, closed_at=? WHERE key=?",
                           (status, snooze_until, closed, key))

    def mark_notified(self, keys: list[str], now: float) -> None:
        for k in keys:
            self.store.execute("UPDATE insights SET notified_at=?, notified_level=level WHERE key=?", (now, k))

    def log(self, kind: str, text: str, now: float | None = None) -> None:
        self.store.execute("INSERT INTO proactive_log(ts, kind, text) VALUES (?,?,?)", (now or time.time(), kind,
                                                                                          text[:4000]))

    def count_log(self, kind: str, since: float) -> int:
        return self.store.query("SELECT COUNT(*) AS n FROM proactive_log WHERE kind=? AND ts>=?",
                                (kind, since))[0]["n"]

    def recent_log(self, kind: str | None = None, limit: int = 50) -> list[dict]:
        if kind:
            return self.store.query("SELECT * FROM proactive_log WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit))
        return self.store.query("SELECT * FROM proactive_log ORDER BY id DESC LIMIT ?", (limit,))
