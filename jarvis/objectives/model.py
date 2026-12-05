"""Persistent state of objectives (one JSON document per objective, saved after every change)."""
from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jarvis.memory.store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS objectives (
    id TEXT PRIMARY KEY, goal TEXT NOT NULL, status TEXT NOT NULL, phase TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user', data TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL, updated REAL NOT NULL, finished REAL
);
CREATE INDEX IF NOT EXISTS idx_objectives_status ON objectives(status);
"""

# objective status
QUEUED, RUNNING, WAITING, PAUSED = "queued", "running", "waiting", "paused"
COMPLETED, PARTIAL, FAILED, CANCELLED = "completed", "partial", "failed", "cancelled"
FINAL = {COMPLETED, PARTIAL, FAILED, CANCELLED}
STATUS_LABEL = {QUEUED: "queued", RUNNING: "running", WAITING: "waiting for you", PAUSED: "paused",
                COMPLETED: "completed (verified)", PARTIAL: "partly done", FAILED: "failed", CANCELLED: "cancelled"}

# phases, in order (build covers build, test, diagnose and improve for each work item)
PHASES = ["understand", "research", "plan", "build", "review", "present"]
PHASE_LABEL = {"understand": "Understanding the objective", "research": "Researching the requirements",
               "plan": "Planning", "build": "Building and testing", "review": "Checking the result",
               "present": "Presenting"}

# work item status
PENDING, ITEM_RUNNING, CHECKING, REPAIRING = "pending", "running", "checking", "repairing"
PASSED, ITEM_FAILED, SKIPPED, ITEM_CANCELLED = "passed", "failed", "skipped", "cancelled"
ITEM_FINAL = {PASSED, ITEM_FAILED, SKIPPED, ITEM_CANCELLED}


def new_objective(goal: str, source: str = "user", repeat_of: str = "") -> dict[str, Any]:
    now = time.time()
    return {"id": uuid.uuid4().hex[:6], "goal": goal.strip()[:2000], "status": QUEUED, "phase": "understand",
            "source": source, "created": now, "updated": now, "finished": None, "repeat_of": repeat_of,
            "understanding": None, "clarifications": [], "research_notes": None, "items": [], "log": [],
            "criteria_results": [], "summary": "", "next_steps": [], "report_path": "", "error": "",
            "task_id": "", "provider": ""}


def new_item(i: int, title: str, agent: str, instructions: str, check: str, depends_on: list[int],
             tools: list[str], needs_approval: list[str], denied: list[str]) -> dict[str, Any]:
    return {"id": i, "title": title[:120], "agent": agent, "instructions": instructions[:4000], "check": check[:600],
            "depends_on": depends_on, "tools": tools, "needs_approval": needs_approval, "denied": denied,
            "status": PENDING, "attempts": 0, "task_ids": [], "report": "", "verdict": "", "reason": "", "fix": "",
            "started": None, "finished": None}


def counts(obj: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for it in obj.get("items", []):
        out[it["status"]] = out.get(it["status"], 0) + 1
    return out


class ObjectiveStore:
    def __init__(self, store: "Store"):
        self.store = store
        with store._lock:
            store.conn.executescript(SCHEMA)

    def save(self, obj: dict[str, Any]) -> None:
        obj["updated"] = time.time()
        self.store.execute(
            "INSERT OR REPLACE INTO objectives(id, goal, status, phase, source, data, created, updated, finished) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (obj["id"], obj["goal"], obj["status"], obj["phase"], obj["source"], json.dumps(obj, default=str),
             obj["created"], obj["updated"], obj["finished"]))

    def get(self, oid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT data FROM objectives WHERE id=?", ((oid or "").strip().lower(),))
        return json.loads(rows[0]["data"]) if rows else None

    def list(self, limit: int = 50, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT data FROM objectives ORDER BY updated DESC LIMIT ?", (limit,))
        out = [json.loads(r["data"]) for r in rows]
        return [o for o in out if statuses is None or o["status"] in statuses]

    def delete(self, oid: str) -> bool:
        if not self.get(oid):
            return False
        self.store.execute("DELETE FROM objectives WHERE id=?", (oid,))
        return True
