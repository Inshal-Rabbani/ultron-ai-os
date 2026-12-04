"""Persistent memory on SQLite (WAL, FTS5 full-text search).

Long-term memories need user approval before agents use them: an agent can only
*propose* a memory (approved=0); the user approves, edits or deletes it in the
Memory viewer or with an explicit "remember ..." command.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from jarvis.core.config import DATA_DIR
from jarvis.memory.domains import DOMAINS, infer_domain, normalise
from jarvis.security.secrets import SecretInMemory, find_secret, redact_secrets

STOPWORDS = set("""a an the and or but if of to in on at by for with from as is are was were be been being am do does did
have has had i me my mine we our you your he she it its they them their this that these those what which who whom whose
when where why how can could should would will shall may might must not no yes so than then there here about into over
under up down out any some all each every much many more most very just also too only own same such get got make made
want like please tell show give find know let jarvis hai ka ki ke ko se mein mera meri mere kya kaise kab""".split())

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'fact',      -- preference | fact | objective | project | knowledge | skill | lesson
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',    -- user | agent:<name>
    approved INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content, tags, content='memories', content_rowid='rowid');
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.rowid, new.content, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.rowid, old.content, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.rowid, old.content, old.tags);
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.rowid, new.content, new.tags);
END;

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, started REAL NOT NULL, summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL, role TEXT NOT NULL, agent TEXT, content TEXT NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, ts);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active', created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS project_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, note TEXT NOT NULL, ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, project TEXT,
    due REAL, done INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, completed REAL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, spec TEXT NOT NULL, action TEXT NOT NULL,
    payload TEXT NOT NULL, next_run REAL, enabled INTEGER NOT NULL DEFAULT 1,
    last_run REAL, created REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, kind TEXT NOT NULL,
    text TEXT NOT NULL, task_id TEXT, ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS watchers (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
    params TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL, triggered REAL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, level TEXT NOT NULL,
    source TEXT NOT NULL, text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', risk TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
    prev_hash TEXT NOT NULL, hash TEXT NOT NULL
);
"""


class Store:
    """Single shared SQLite connection guarded by a lock (safe across threads)."""

    def __init__(self, path: Path | str = DATA_DIR / "jarvis.db"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            self._migrate()

    # -- low level -------------------------------------------------------
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -- memories --------------------------------------------------------
    def _migrate(self) -> None:
        """V2.5: memory domains, source attribution and proposed replacements (added in place, data kept)."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(memories)").fetchall()}
        for col in ("domain", "source_ref", "supersedes"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE memories ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        todo = self.conn.execute("SELECT id, kind, content, tags FROM memories WHERE domain=''").fetchall()
        if todo:   # make sure the full-text index matches the table before the UPDATE triggers touch it
            self.conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        for r in todo:
            self.conn.execute("UPDATE memories SET domain=? WHERE id=?",
                              (infer_domain(r["kind"], r["content"], r["tags"]), r["id"]))
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_domain ON memories(domain)")
        # V2.10: scheduled jobs record consecutive failures so the proactive scan can report broken workflows
        scols = {r[1] for r in self.conn.execute("PRAGMA table_info(schedules)").fetchall()}
        if "failures" not in scols:
            self.conn.execute("ALTER TABLE schedules ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
        if "last_error" not in scols:
            self.conn.execute("ALTER TABLE schedules ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")

    def add_memory(self, content: str, kind: str = "fact", tags: str = "", source: str = "user",
                   approved: bool = False, domain: str | None = None, source_ref: str = "",
                   supersedes: str = "") -> str:
        """Store a memory. Raises SecretInMemory for passwords, keys, tokens, card or ID numbers."""
        what = find_secret(f"{content} {tags}")
        if what:
            raise SecretInMemory(what)
        mid = uuid.uuid4().hex[:12]
        now = time.time()
        domain = normalise(domain) or infer_domain(kind, content, tags)
        self.execute(
            "INSERT INTO memories(id, kind, content, tags, source, approved, created, updated, domain, source_ref, "
            "supersedes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (mid, kind, content.strip(), tags, source, int(approved), now, now, domain,
             redact_secrets(source_ref or "")[:500], supersedes or ""),
        )
        return mid

    def update_memory(self, mid: str, content: str | None = None, kind: str | None = None,
                      tags: str | None = None, approved: bool | None = None, domain: str | None = None) -> bool:
        row = self.get_memory(mid)
        if not row:
            return False
        what = find_secret(f"{content or ''} {tags or ''}")
        if what:
            raise SecretInMemory(what)
        if domain is not None and normalise(domain) is None:
            raise ValueError(f"unknown memory domain '{domain}'")
        self.execute(
            "UPDATE memories SET content=?, kind=?, tags=?, approved=?, domain=?, updated=? WHERE id=?",
            (
                content if content is not None else row["content"],
                kind if kind is not None else row["kind"],
                tags if tags is not None else row["tags"],
                int(approved) if approved is not None else row["approved"],
                normalise(domain) if domain is not None else row["domain"],
                time.time(),
                mid,
            ),
        )
        return True

    def approve_memory(self, mid: str) -> bool:
        """User approval. A pending replacement ('supersedes') takes the place of the memory it replaces."""
        row = self.get_memory(mid)
        if not row:
            return False
        self.update_memory(mid, approved=True)
        if row.get("supersedes"):
            self.delete_memory(row["supersedes"])
            self.execute("UPDATE memories SET supersedes='' WHERE id=?", (mid,))
        return True

    def delete_domain(self, domain: str) -> int:
        """User-controlled deletion of a whole domain. Returns how many memories were removed."""
        d = normalise(domain)
        if d is None:
            raise ValueError(f"unknown memory domain '{domain}'")
        return self.execute("DELETE FROM memories WHERE domain=?", (d,)).rowcount

    def domain_counts(self) -> dict[str, int]:
        counts = {d: 0 for d in DOMAINS}
        for r in self.query("SELECT domain, COUNT(*) AS n FROM memories GROUP BY domain"):
            counts[r["domain"]] = r["n"]
        return counts

    def delete_memory(self, mid: str) -> bool:
        return self.execute("DELETE FROM memories WHERE id=?", (mid,)).rowcount > 0

    def get_memory(self, mid: str) -> dict | None:
        rows = self.query("SELECT * FROM memories WHERE id=?", (mid,))
        return rows[0] if rows else None

    def list_memories(self, approved: bool | None = None, kind: str | None = None, limit: int = 500,
                      domain: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM memories WHERE 1=1", []
        if approved is not None:
            sql += " AND approved=?"
            params.append(int(approved))
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if domain:
            sql += " AND domain=?"
            params.append(normalise(domain) or domain)
        sql += " ORDER BY updated DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, tuple(params))

    def search_memories(self, text: str, approved_only: bool = True, limit: int = 10,
                        domains: list[str] | None = None) -> list[dict]:
        """Keyword (FTS5 bm25) search. Semantic search is in jarvis/memory/semantic.py and builds on this."""
        words = [t for t in "".join(c if c.isalnum() else " " for c in text).split() if len(t) > 1]
        terms = [t for t in words if t.lower() not in STOPWORDS] or words   # "what am I ..." must not match "I am ..."
        if not terms:
            return []
        doms = [normalise(d) or d for d in (domains or [])]
        dom_sql = f" AND m.domain IN ({','.join('?' * len(doms))})" if doms else ""
        fts = " OR ".join(f'"{t}"' for t in terms[:12])
        sql = (
            "SELECT m.* FROM memories_fts f JOIN memories m ON m.rowid = f.rowid "
            "WHERE memories_fts MATCH ?" + (" AND m.approved=1" if approved_only else "") + dom_sql +
            " ORDER BY bm25(memories_fts) LIMIT ?"
        )
        try:
            return self.query(sql, (fts, *doms, limit))
        except sqlite3.OperationalError:
            like = f"%{text}%"
            return self.query(
                "SELECT * FROM memories m WHERE content LIKE ?" + (" AND approved=1" if approved_only else "")
                + dom_sql + " LIMIT ?", (like, *doms, limit),
            )

    # -- conversations -----------------------------------------------------
    def new_conversation(self) -> str:
        cid = uuid.uuid4().hex[:12]
        self.execute("INSERT INTO conversations(id, started) VALUES (?,?)", (cid, time.time()))
        return cid

    def add_message(self, conversation_id: str, role: str, content: str, agent: str | None = None) -> None:
        self.execute(
            "INSERT INTO messages(conversation_id, role, agent, content, ts) VALUES (?,?,?,?,?)",
            (conversation_id, role, agent, redact_secrets(content), time.time()),   # no credentials in history
        )

    def recent_messages(self, conversation_id: str, limit: int = 20) -> list[dict]:
        rows = self.query(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conversation_id, limit)
        )
        return list(reversed(rows))

    def set_conversation_summary(self, conversation_id: str, summary: str) -> None:
        self.execute("UPDATE conversations SET summary=? WHERE id=?", (summary, conversation_id))

    # -- projects ----------------------------------------------------------
    def upsert_project(self, name: str, description: str = "", status: str = "active") -> str:
        now = time.time()
        existing = self.query("SELECT id FROM projects WHERE lower(name)=lower(?)", (name,))
        if existing:
            pid = existing[0]["id"]
            self.execute(
                "UPDATE projects SET description=COALESCE(NULLIF(?, ''), description), status=?, updated=? WHERE id=?",
                (description, status, now, pid),
            )
            return pid
        pid = uuid.uuid4().hex[:10]
        self.execute(
            "INSERT INTO projects(id, name, description, status, created, updated) VALUES (?,?,?,?,?,?)",
            (pid, name, description, status, now, now),
        )
        return pid

    def list_projects(self) -> list[dict]:
        return self.query("SELECT * FROM projects ORDER BY updated DESC")

    def add_project_note(self, project_name: str, note: str) -> str:
        pid = self.upsert_project(project_name)
        self.execute("INSERT INTO project_notes(project_id, note, ts) VALUES (?,?,?)", (pid, note, time.time()))
        return pid

    def project_notes(self, project_name: str, limit: int = 50) -> list[dict]:
        return self.query(
            "SELECT n.* FROM project_notes n JOIN projects p ON p.id=n.project_id "
            "WHERE lower(p.name)=lower(?) ORDER BY n.ts DESC LIMIT ?",
            (project_name, limit),
        )

    # -- todos -------------------------------------------------------------
    def add_todo(self, title: str, project: str | None = None, due: float | None = None) -> int:
        cur = self.execute(
            "INSERT INTO todos(title, project, due, created) VALUES (?,?,?,?)", (title, project, due, time.time())
        )
        return int(cur.lastrowid)

    def complete_todo(self, todo_id: int) -> bool:
        return self.execute(
            "UPDATE todos SET done=1, completed=? WHERE id=? AND done=0", (time.time(), todo_id)
        ).rowcount > 0

    def list_todos(self, include_done: bool = False) -> list[dict]:
        sql = "SELECT * FROM todos" + ("" if include_done else " WHERE done=0") + " ORDER BY COALESCE(due, 9e18), id"
        return self.query(sql)

    # -- activity ----------------------------------------------------------
    def log_activity(self, agent: str, kind: str, text: str, task_id: str | None = None) -> None:
        self.execute(
            "INSERT INTO agent_activity(agent, kind, text, task_id, ts) VALUES (?,?,?,?,?)",
            (agent, kind, text[:4000], task_id, time.time()),
        )

    def recent_activity(self, limit: int = 200) -> list[dict]:
        return list(reversed(self.query("SELECT * FROM agent_activity ORDER BY id DESC LIMIT ?", (limit,))))

    # -- tasks (persisted state for the task engine) -----------------------
    def save_task(self, task_id: str, title: str, status: str, data: dict) -> None:
        now = time.time()
        self.execute(
            "INSERT INTO tasks(id, title, status, data, created, updated) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, status=excluded.status, data=excluded.data, updated=excluded.updated",
            (task_id, title, status, json.dumps(data, default=str), now, now),
        )

    def load_tasks(self, limit: int = 200) -> list[dict]:
        rows = self.query("SELECT * FROM tasks ORDER BY created DESC LIMIT ?", (limit,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows
