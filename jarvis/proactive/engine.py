"""Proactive engine: periodic scan, notification policy, daily briefing, and user-only actions on insights."""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from jarvis.core import events
from jarvis.proactive import detectors
from jarvis.proactive.insights import CATEGORIES, LEVELS, InsightStore

if TYPE_CHECKING:
    from jarvis.automation.task_engine import Task
    from jarvis.core.services import Services

log = logging.getLogger(__name__)
DAY = 86400
USER_SOURCES = ("chat", "voice", "ui", "user")

DEFAULTS: dict[str, Any] = {
    "enabled": True, "scan_minutes": 60, "notify": True, "speak": False, "min_level": "attention",
    "quiet_hours": "22:00-07:00", "max_per_day": 4, "remind_days": 3, "project_stale_days": 7,
    "skill_min_mentions": 3, "categories": {c: True for c in CATEGORIES},
}


def parse_quiet(spec: str) -> tuple[dt.time, dt.time] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return None
    a, b, c, d = (int(x) for x in m.groups())
    if a > 23 or c > 23 or b > 59 or d > 59:
        return None
    return dt.time(a, b), dt.time(c, d)


def in_quiet_hours(spec: str, now: float) -> bool:
    q = parse_quiet(spec)
    if not q or q[0] == q[1]:
        return False
    t = dt.datetime.fromtimestamp(now).time()
    start, end = q
    return start <= t < end if start < end else (t >= start or t < end)


def _clean(arg: str) -> str:
    """Action arguments come from stored records: keep them to plain words before they become a command."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s.+#'\-]", " ", str(arg or ""))).strip()[:80]


class ProactiveEngine:
    def __init__(self, services: "Services"):
        self.s = services
        self.insights = InsightStore(services.store)
        self._lock = threading.Lock()
        self.last_scan: dict[str, Any] = {}

    # -- preferences ------------------------------------------------------------------------------------------
    def cfg(self) -> dict[str, Any]:
        user = self.s.settings.get("proactive", {}) or {}
        out = {**DEFAULTS, **user}
        out["categories"] = {**DEFAULTS["categories"], **(user.get("categories") or {})}
        if out["min_level"] not in LEVELS:
            out["min_level"] = "attention"
        return out

    # -- scanning ---------------------------------------------------------------------------------------------
    def scan(self, notify: bool = True, now: float | None = None) -> dict[str, Any]:
        """Run every enabled detector, store the results and (optionally) notify. Read-only apart from its own
        insight table and log."""
        now = now or time.time()
        cfg = self.cfg()
        with self._lock:
            enabled = {c for c, on in cfg["categories"].items() if on}
            found, errors = detectors.run_all(self.s, now, cfg, enabled)
            # disabled categories are 'covered' too, so what they found earlier is cleared, not left hanging
            covered = (enabled - set(errors)) | (set(CATEGORIES) - enabled)
            counts = self.insights.sync(found, now, covered)
            counts["errors"] = errors
            self.insights.log("scan", f"{counts['found']} found, {counts['new']} new, {counts['resolved']} resolved"
                              + (f"; errors: {errors}" if errors else ""), now)
            counts["notified"] = self.notify_due(now) if notify else []
            self.last_scan = {**counts, "time": now}
        for name, err in errors.items():
            log.warning("proactive detector %s failed: %s", name, err)
        self.s.bus.publish(events.INSIGHTS_UPDATED, found=counts["found"], new=counts["new"],
                           resolved=counts["resolved"])
        return counts

    # -- notifications -------------------------------------------------------------------------------------------
    def due_for_notice(self, now: float | None = None) -> list[dict]:
        """Open insights that the preferences allow notifying about now (ignoring quiet hours and the daily cap)."""
        now = now or time.time()
        cfg = self.cfg()
        floor, remind = LEVELS[cfg["min_level"]], float(cfg["remind_days"]) * DAY
        out = []
        for i in self.insights.list("open"):
            if not cfg["categories"].get(i["category"], True) or LEVELS[i["level"]] < floor:
                continue
            if i["notified_at"] is None or LEVELS[i["level"]] > LEVELS.get(i["notified_level"] or "info", 0) \
                    or now - i["notified_at"] >= remind:
                out.append(i)
        return out

    def why_quiet(self, now: float | None = None) -> str:
        """Why nothing may be notified right now ('' if notifications are allowed)."""
        now = now or time.time()
        cfg = self.cfg()
        if not cfg["enabled"] or not cfg["notify"]:
            return "notifications are off"
        if self.s.security.stopped:
            return "emergency stop is active"
        if in_quiet_hours(cfg["quiet_hours"], now):
            return f"quiet hours ({cfg['quiet_hours']})"
        day_start = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()
        if self.insights.count_log("notify", day_start) >= int(cfg["max_per_day"]):
            return f"today's limit of {cfg['max_per_day']} notification(s) is reached"
        return ""

    def notify_due(self, now: float | None = None) -> list[str]:
        """At most one notification per scan, combining everything due. Returns the insight ids notified."""
        now = now or time.time()
        if self.why_quiet(now):
            return []
        due = self.due_for_notice(now)
        if not due:
            return []
        cfg = self.cfg()
        if len(due) == 1:
            i = due[0]
            text = f"{i['title']}." + (f" {i['detail']}" if i["detail"] else "")
            if i["action"]:
                text += f" Say 'accept insight {i['id']}' to {i['action']['label'].lower()}, or 'dismiss insight " \
                        f"{i['id']}'."
        else:
            text = f"{len(due)} things for your attention:\n" + "\n".join(
                f"- {i['title']} [{i['id']}]" for i in due[:6]) + (f"\n…and {len(due) - 6} more" if len(due) > 6
                                                                    else "") + "\nDetails on the Insights page."
        self.s.notify("JARVIS: for your attention", text)
        orch = self.s.extras.get("orchestrator")
        if orch is not None:
            orch.reply(text, "assistant", speak=bool(cfg["speak"]))
        self.insights.mark_notified([i["key"] for i in due], now)
        self.insights.log("notify", text, now)
        self.s.audit.record("proactive", "proactive.notify", ", ".join(i["id"] for i in due), "read", "ok",
                            {"count": len(due)})
        return [i["id"] for i in due]

    # -- user actions ------------------------------------------------------------------------------------------
    def _need_user(self, source: str, what: str) -> None:
        if source not in USER_SOURCES:
            self.s.audit.record(source, f"proactive.{what}", "", "write", "refused", {"why": "user only"})
            raise PermissionError(f"only you can {what} an insight")

    def _find(self, ref: str) -> dict:
        i = self.insights.get(ref)
        if not i:
            raise ValueError(f"no insight '{ref}' (the Insights page lists them)")
        return i

    def dismiss(self, ref: str, source: str = "ui") -> dict:
        self._need_user(source, "dismiss")
        i = self._find(ref)
        self.insights.set_status(i["key"], "dismissed")
        self.s.audit.record("user", "proactive.dismiss", i["id"], "write", "ok", {"title": i["title"]})
        self.s.bus.publish(events.INSIGHTS_UPDATED, found=0, new=0, resolved=0)
        return i

    def snooze(self, ref: str, days: float = 3, source: str = "ui", now: float | None = None) -> dict:
        self._need_user(source, "snooze")
        if not 0 < days <= 90:
            raise ValueError("snooze for 1 to 90 days")
        i = self._find(ref)
        until = (now or time.time()) + days * DAY
        self.insights.set_status(i["key"], "snoozed", until)
        self.s.audit.record("user", "proactive.snooze", i["id"], "write", "ok", {"days": days})
        self.s.bus.publish(events.INSIGHTS_UPDATED, found=0, new=0, resolved=0)
        return i

    def accept(self, ref: str, source: str = "ui") -> tuple[str, "Task | None"]:
        """Run an insight's suggested action through the normal command path (all permissions still apply).
        Returns (message, task or None)."""
        self._need_user(source, "accept")
        i = self._find(ref)
        act = i["action"]
        if not act:
            raise ValueError("that insight has no suggested action; you can dismiss or snooze it")
        if i["status"] not in ("open", "snoozed"):
            raise ValueError(f"that insight is {i['status']}")
        kind, arg = act["kind"], _clean(act.get("arg", ""))
        commands = {
            "next_step": f"Suggest the next concrete step for my project '{arg}'. Look at its notes, history and "
                         f"open to-dos, and keep it short.",
            "learn": f"learn {arg}",
            "self_check": "self check",
            "propose_fix": f"propose a fix for issue {arg}",
            "reverify": f"re-verify skill {arg}",
        }
        self.s.audit.record("user", "proactive.accept", i["id"], "write", "ok", {"action": kind, "arg": arg})
        self.insights.set_status(i["key"], "done")
        self.s.bus.publish(events.INSIGHTS_UPDATED, found=0, new=0, resolved=0)
        if kind == "open":
            return f"Open the {arg} page to deal with it.", None
        if kind not in commands:
            raise ValueError(f"unknown action {kind}")
        orch = self.s.extras.get("orchestrator")
        if orch is None:
            raise RuntimeError("the orchestrator isn't running")
        # the user accepted it, so it runs as their command: approvals and permission checks still apply
        task = orch.handle(commands[kind], "chat")
        return f"{act['label']}: started.", task

    # -- briefing -------------------------------------------------------------------------------------------------
    def briefing(self, now: float | None = None, rescan: bool = True) -> str:
        from jarvis.proactive.briefing import build

        now = now or time.time()
        if rescan:
            try:
                self.scan(notify=False, now=now)
            except Exception:  # noqa: BLE001
                log.exception("scan before briefing failed")
        text = build(self, now)
        self.insights.log("briefing", text, now)
        return text


def get_proactive(services: "Services") -> ProactiveEngine:
    eng = services.extras.get("proactive")
    if eng is None:
        eng = services.extras["proactive"] = ProactiveEngine(services)
    return eng
