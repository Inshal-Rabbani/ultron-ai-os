"""Persistent scheduler (SQLite-backed): one-shot reminders, intervals and daily jobs.

Actions are names in a small registry (e.g. "reminder", "briefing", "run_tool"), never
arbitrary code, so a stored schedule cannot execute anything that was not built in.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)


def next_daily(hhmm: str, now: float | None = None) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    base = dt.datetime.fromtimestamp(now or time.time())
    run = base.replace(hour=h, minute=m, second=0, microsecond=0)
    if run.timestamp() <= base.timestamp():
        run += dt.timedelta(days=1)
    return run.timestamp()


class Scheduler:
    def __init__(self, services: "Services", tick_s: float = 5.0):
        self.services = services
        self.tick_s = tick_s
        self.actions: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def register_action(self, name: str, fn: Callable[[dict[str, Any]], None]) -> None:
        self.actions[name] = fn

    # -- creation ----------------------------------------------------------
    def _insert(self, kind: str, spec: str, action: str, payload: dict, next_run: float) -> str:
        if action not in self.actions:
            raise ValueError(f"Unknown scheduled action '{action}'")
        sid = uuid.uuid4().hex[:10]
        self.services.store.execute(
            "INSERT INTO schedules(id, kind, spec, action, payload, next_run, created) VALUES (?,?,?,?,?,?,?)",
            (sid, kind, spec, action, json.dumps(payload), next_run, time.time()),
        )
        self.services.audit.record("scheduler", "schedule.create", f"{action}:{kind}:{spec}", detail=payload)
        return sid

    def at(self, when: float, action: str, payload: dict) -> str:
        return self._insert("once", str(when), action, payload, when)

    def every(self, seconds: int, action: str, payload: dict) -> str:
        if seconds < 60:
            raise ValueError("Minimum interval is 60 seconds")
        return self._insert("interval", str(int(seconds)), action, payload, time.time() + seconds)

    def daily(self, hhmm: str, action: str, payload: dict) -> str:
        return self._insert("daily", hhmm, action, payload, next_daily(hhmm))

    def cancel(self, sid: str) -> bool:
        ok = self.services.store.execute("UPDATE schedules SET enabled=0 WHERE id=?", (sid,)).rowcount > 0
        if ok:
            self.services.audit.record("user", "schedule.cancel", sid)
        return ok

    def list(self, include_disabled: bool = False) -> list[dict]:
        sql = "SELECT * FROM schedules" + ("" if include_disabled else " WHERE enabled=1") + " ORDER BY next_run"
        rows = self.services.store.query(sql)
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    # -- loop --------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            try:
                self.run_due()
            except Exception:
                log.exception("scheduler tick failed")

    def run_due(self, now: float | None = None) -> int:
        now = now or time.time()
        due = self.services.store.query(
            "SELECT * FROM schedules WHERE enabled=1 AND next_run IS NOT NULL AND next_run<=?", (now,)
        )
        for row in due:
            if row["kind"] == "once":
                nxt, enabled = None, 0
            elif row["kind"] == "interval":
                nxt, enabled = now + int(row["spec"]), 1
            else:
                nxt, enabled = next_daily(row["spec"], now), 1
            # Advance first so a crashing action cannot fire in a tight loop.
            self.services.store.execute(
                "UPDATE schedules SET next_run=?, enabled=?, last_run=? WHERE id=?", (nxt, enabled, now, row["id"])
            )
            if self.services.security.stopped:
                continue
            fn = self.actions.get(row["action"])
            if not fn:
                log.warning("No handler for scheduled action %s", row["action"])
                continue
            try:
                fn(json.loads(row["payload"]))
                if row.get("failures"):
                    self.services.store.execute("UPDATE schedules SET failures=0, last_error='' WHERE id=?",
                                                (row["id"],))
            except Exception as e:
                log.exception("scheduled action %s failed", row["action"])
                self.services.store.execute("UPDATE schedules SET failures=failures+1, last_error=? WHERE id=?",
                                            (f"{type(e).__name__}: {e}"[:500], row["id"]))
        return len(due)
