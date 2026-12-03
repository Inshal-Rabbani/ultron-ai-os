"""Tamper-evident audit log: every row stores the SHA-256 of the previous row."""
from __future__ import annotations

import hashlib
import json
import threading
import time

from jarvis.memory.store import Store

GENESIS = "0" * 64


class AuditLog:
    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    @staticmethod
    def _digest(prev: str, ts: float, actor: str, action: str, target: str, risk: str, decision: str, detail: str) -> str:
        payload = json.dumps([prev, round(ts, 6), actor, action, target, risk, decision, detail], ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def record(self, actor: str, action: str, target: str = "", risk: str = "", decision: str = "",
               detail: str | dict = "") -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail, default=str, ensure_ascii=False)
        detail = detail[:4000]
        target = str(target)[:1000]
        with self._lock:
            last = self.store.query("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
            prev = last[0]["hash"] if last else GENESIS
            ts = time.time()
            h = self._digest(prev, ts, actor, action, target, risk, decision, detail)
            self.store.execute(
                "INSERT INTO audit_log(ts, actor, action, target, risk, decision, detail, prev_hash, hash) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (ts, actor, action, target, risk, decision, detail, prev, h),
            )

    def recent(self, limit: int = 300) -> list[dict]:
        return list(reversed(self.store.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))))

    def verify_chain(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_id)."""
        prev = GENESIS
        for r in self.store.query("SELECT * FROM audit_log ORDER BY id"):
            expected = self._digest(prev, r["ts"], r["actor"], r["action"], r["target"], r["risk"], r["decision"], r["detail"])
            if r["prev_hash"] != prev or r["hash"] != expected:
                return False, r["id"]
            prev = r["hash"]
        return True, None
