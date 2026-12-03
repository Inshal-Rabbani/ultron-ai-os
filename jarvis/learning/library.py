"""Skill library: persistent, versioned skills with honest mastery stages.

A skill has a stable identity (name, enabled flag, approval) and a history of versions. Each version holds the
instructions, optional executable code and tests, dependencies, required permissions, source references,
test results, limitations and a confidence score. Changing a skill always creates a new version, so any change
can be rolled back. Approval for real-world use belongs to one version: a new version must be approved again.

Stages (see docs/V2_ROADMAP.md): discovered < understood < implemented < tested < verified < approved.
"approved" is never stored by the learning pipeline. It is derived from the user's approval of the current
version.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jarvis.memory.store import Store

STAGES = ("discovered", "understood", "implemented", "tested", "verified", "approved")
MIN_TESTS_FOR_VERIFIED = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    current_version INTEGER NOT NULL DEFAULT 1,
    approved_version INTEGER,             -- the version the USER approved for real use (NULL = none)
    enabled INTEGER NOT NULL DEFAULT 1,
    needs_review TEXT NOT NULL DEFAULT '', -- why it should be re-checked (sources changed, failures...)
    uses INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_versions (
    skill_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'procedure',   -- code | procedure
    stage TEXT NOT NULL DEFAULT 'discovered',
    instructions TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL DEFAULT '',
    tests TEXT NOT NULL DEFAULT '',
    dependencies TEXT NOT NULL DEFAULT '[]',
    permissions TEXT NOT NULL DEFAULT '[]',
    sources TEXT NOT NULL DEFAULT '[]',       -- [{ref, title, kind, sha256, fetched}]
    test_results TEXT NOT NULL DEFAULT '{}',  -- {passed, failed, total, output, ran_at}
    limitations TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0,
    last_verified REAL,
    note TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    PRIMARY KEY (skill_id, version)
);
CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(skill_id UNINDEXED, name, description, instructions);
CREATE TABLE IF NOT EXISTS learning_sessions (
    id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',   -- running | finished | failed | cancelled
    stage TEXT NOT NULL DEFAULT 'discovered',
    sources TEXT NOT NULL DEFAULT '[]',
    analysis TEXT NOT NULL DEFAULT '{}',
    plan TEXT NOT NULL DEFAULT '[]',
    skill_id TEXT,
    report TEXT NOT NULL DEFAULT '',
    task_id TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
"""

_JSON_FIELDS = ("dependencies", "permissions", "sources", "test_results")


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return (s or "skill")[:60]


def stage_index(stage: str) -> int:
    return STAGES.index(stage) if stage in STAGES else 0


class SkillLibrary:
    def __init__(self, store: "Store"):
        self.store = store
        with store._lock:
            store.conn.executescript(SCHEMA)

    # -- reading ------------------------------------------------------------------
    def _decode(self, row: dict) -> dict:
        for f in _JSON_FIELDS:
            if f in row and isinstance(row[f], str):
                try:
                    row[f] = json.loads(row[f] or ("{}" if f == "test_results" else "[]"))
                except ValueError:
                    row[f] = {} if f == "test_results" else []
        return row

    def get(self, name_or_id: str) -> dict | None:
        rows = self.store.query("SELECT * FROM skills WHERE id=? OR name=?", (name_or_id, slug(name_or_id)))
        if not rows:
            return None
        s = rows[0]
        v = self.version(s["id"], s["current_version"]) or {}
        merged = {**v, **s}
        merged["approved"] = bool(s["enabled"]) and s["approved_version"] == s["current_version"]
        merged["effective_stage"] = "approved" if merged["approved"] else v.get("stage", "discovered")
        return merged

    def version(self, skill_id: str, version: int) -> dict | None:
        rows = self.store.query("SELECT * FROM skill_versions WHERE skill_id=? AND version=?", (skill_id, version))
        return self._decode(rows[0]) if rows else None

    def versions(self, skill_id: str) -> list[dict]:
        return [self._decode(r) for r in self.store.query(
            "SELECT * FROM skill_versions WHERE skill_id=? ORDER BY version DESC", (skill_id,))]

    def list(self) -> list[dict]:
        out = []
        for s in self.store.query("SELECT * FROM skills ORDER BY updated DESC"):
            full = self.get(s["id"])
            if full:
                out.append(full)
        return out

    def search(self, text: str, limit: int = 5, usable_only: bool = True) -> list[dict]:
        terms = [t for t in re.findall(r"[A-Za-z0-9]+", text or "") if len(t) > 2][:12]
        if not terms:
            return []
        q = " OR ".join(f'"{t}"' for t in terms)
        try:
            ids = [r["skill_id"] for r in self.store.query(
                "SELECT skill_id FROM skills_fts WHERE skills_fts MATCH ? ORDER BY bm25(skills_fts) LIMIT ?",
                (q, limit * 3))]
        except Exception:
            return []
        out = []
        for sid in ids:
            s = self.get(sid)
            if s and (not usable_only or (s["enabled"] and stage_index(s["stage"]) >= stage_index("understood"))):
                out.append(s)
        return out[:limit]

    # -- writing ------------------------------------------------------------------
    def save(self, name: str, description: str, *, kind: str = "procedure", stage: str = "understood",
             instructions: str = "", code: str = "", tests: str = "", dependencies: list | None = None,
             permissions: list | None = None, sources: list | None = None, test_results: dict | None = None,
             limitations: str = "", confidence: float = 0.0, note: str = "") -> tuple[str, int]:
        """Create the skill, or add a new version of it. Returns (skill_id, version)."""
        if stage == "approved":
            raise ValueError("only the user can approve a skill")
        from jarvis.security.secrets import redact_secrets

        # no credentials in the skill library (tutorials sometimes paste real keys)
        description, instructions, code, tests = (redact_secrets(x or "") for x in (description, instructions, code, tests))
        if any("[REDACTED]" in x for x in (instructions, code, tests)):
            limitations = (limitations + "; " if limitations else "") + "credential values found in the sources were removed"
        now = time.time()
        key = slug(name)
        existing = self.store.query("SELECT * FROM skills WHERE name=?", (key,))
        if existing:
            sid = existing[0]["id"]
            version = int(self.store.query("SELECT MAX(version) AS v FROM skill_versions WHERE skill_id=?",
                                           (sid,))[0]["v"] or 0) + 1
            self.store.execute("UPDATE skills SET description=?, current_version=?, needs_review='', updated=? WHERE id=?",
                               (description or existing[0]["description"], version, now, sid))
        else:
            sid, version = uuid.uuid4().hex[:10], 1
            self.store.execute("INSERT INTO skills(id, name, description, current_version, created, updated) "
                               "VALUES (?,?,?,?,?,?)", (sid, key, description, 1, now, now))
        tr = test_results or {}
        self.store.execute(
            "INSERT INTO skill_versions(skill_id, version, kind, stage, instructions, code, tests, dependencies, "
            "permissions, sources, test_results, limitations, confidence, last_verified, note, created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, version, kind, stage, instructions, code, tests, json.dumps(dependencies or []),
             json.dumps(permissions or []), json.dumps(sources or []), json.dumps(tr), limitations,
             float(max(0.0, min(1.0, confidence))), now if stage == "verified" else None, note, now))
        self._index(sid, key, description, instructions)
        return sid, version

    def record_tests(self, skill_id: str, version: int, passed: int, failed: int, output: str) -> str:
        """Store a test run and move the stage to tested/verified. Returns the new stage."""
        total = passed + failed
        verified = total >= MIN_TESTS_FOR_VERIFIED and failed == 0
        stage = "verified" if verified else "tested"
        results = {"passed": passed, "failed": failed, "total": total, "output": output[-4000:], "ran_at": time.time()}
        self.store.execute(
            "UPDATE skill_versions SET test_results=?, stage=?, last_verified=? WHERE skill_id=? AND version=?",
            (json.dumps(results), stage, time.time() if verified else None, skill_id, version))
        self.store.execute("UPDATE skills SET updated=? WHERE id=?", (time.time(), skill_id))
        return stage

    def set_confidence(self, skill_id: str, version: int, confidence: float, limitations: str | None = None) -> None:
        self.store.execute("UPDATE skill_versions SET confidence=? WHERE skill_id=? AND version=?",
                           (float(max(0.0, min(1.0, confidence))), skill_id, version))
        if limitations is not None:
            self.store.execute("UPDATE skill_versions SET limitations=? WHERE skill_id=? AND version=?",
                               (limitations, skill_id, version))

    def approve(self, skill_id: str) -> tuple[bool, str]:
        """User action only (UI button / user command), never an agent tool."""
        s = self.get(skill_id)
        if not s:
            return False, "No such skill"
        if not s["enabled"]:
            return False, "Enable the skill first"
        if s["kind"] == "code" and s["stage"] != "verified":
            return False, f"Code skills must pass their tests (stage 'verified') before approval; this one is '{s['stage']}'"
        if s["kind"] == "procedure" and stage_index(s["stage"]) < stage_index("understood"):
            return False, "This procedure has not been analysed yet"
        self.store.execute("UPDATE skills SET approved_version=?, updated=? WHERE id=?",
                           (s["current_version"], time.time(), s["id"]))
        return True, f"Approved {s['name']} v{s['current_version']} for real use"

    def revoke(self, skill_id: str) -> None:
        self.store.execute("UPDATE skills SET approved_version=NULL, updated=? WHERE id=?", (time.time(), skill_id))

    def set_enabled(self, skill_id: str, enabled: bool) -> None:
        self.store.execute("UPDATE skills SET enabled=?, updated=? WHERE id=?", (int(enabled), time.time(), skill_id))

    def rollback(self, skill_id: str, to_version: int) -> int:
        """Make an old version current again, as a NEW version (history is never rewritten). Needs re-approval."""
        old = self.version(skill_id, to_version)
        s = self.store.query("SELECT * FROM skills WHERE id=?", (skill_id,))
        if not old or not s:
            raise ValueError("unknown skill or version")
        _, v = self.save(s[0]["name"], s[0]["description"], kind=old["kind"], stage=old["stage"],
                         instructions=old["instructions"], code=old["code"], tests=old["tests"],
                         dependencies=old["dependencies"], permissions=old["permissions"], sources=old["sources"],
                         test_results=old["test_results"], limitations=old["limitations"],
                         confidence=old["confidence"], note=f"rollback to v{to_version}")
        if old.get("last_verified"):
            self.store.execute("UPDATE skill_versions SET last_verified=? WHERE skill_id=? AND version=?",
                               (old["last_verified"], skill_id, v))
        return v

    def mark_review(self, skill_id: str, reason: str) -> None:
        self.store.execute("UPDATE skills SET needs_review=?, updated=? WHERE id=?", (reason[:300], time.time(), skill_id))

    def record_use(self, skill_id: str) -> None:
        self.store.execute("UPDATE skills SET uses=uses+1 WHERE id=?", (skill_id,))

    def delete(self, skill_id: str) -> bool:
        self.store.execute("DELETE FROM skill_versions WHERE skill_id=?", (skill_id,))
        self.store.execute("DELETE FROM skills_fts WHERE skill_id=?", (skill_id,))
        return self.store.execute("DELETE FROM skills WHERE id=?", (skill_id,)).rowcount > 0

    def _index(self, sid: str, name: str, description: str, instructions: str) -> None:
        self.store.execute("DELETE FROM skills_fts WHERE skill_id=?", (sid,))
        self.store.execute("INSERT INTO skills_fts(skill_id, name, description, instructions) VALUES (?,?,?,?)",
                           (sid, name.replace("_", " "), description, instructions[:20000]))

    # -- learning sessions -----------------------------------------------------------
    def new_session(self, objective: str, sources: list[str], task_id: str | None = None) -> str:
        sid, now = uuid.uuid4().hex[:10], time.time()
        self.store.execute("INSERT INTO learning_sessions(id, objective, sources, task_id, created, updated) "
                           "VALUES (?,?,?,?,?,?)", (sid, objective, json.dumps(sources), task_id, now, now))
        return sid

    def update_session(self, sid: str, **fields: Any) -> None:
        if not fields:
            return
        cols, vals = [], []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            vals.append(json.dumps(v) if isinstance(v, (list, dict)) else v)
        cols.append("updated=?")
        vals += [time.time(), sid]
        self.store.execute(f"UPDATE learning_sessions SET {', '.join(cols)} WHERE id=?", tuple(vals))

    def sessions(self, limit: int = 50) -> list[dict]:
        rows = self.store.query("SELECT * FROM learning_sessions ORDER BY created DESC LIMIT ?", (limit,))
        for r in rows:
            for f in ("sources", "analysis", "plan"):
                try:
                    r[f] = json.loads(r[f])
                except ValueError:
                    pass
        return rows
