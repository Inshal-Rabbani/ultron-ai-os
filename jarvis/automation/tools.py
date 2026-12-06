"""Scheduling, reminders and daily briefing tools."""
from __future__ import annotations

import datetime as dt
import logging
import re
import time

from jarvis.core import system_info
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk


def parse_when(when: str, now: float | None = None) -> float:
    """Accepts 'in 10 minutes', '10m', '2h', '14:30', '2026-12-03 14:30', ISO strings."""
    now = now or time.time()
    s = when.strip().lower()
    m = re.match(r"^(in\s+)?(\d+(?:\.\d+)?)\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)$", s)
    if m:
        n, unit = float(m.group(2)), m.group(3)[0]
        return now + n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    m = re.match(r"^(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", s)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        base = dt.datetime.fromtimestamp(now)
        t = base.replace(hour=h, minute=mi, second=0, microsecond=0)
        if t.timestamp() <= now:
            t += dt.timedelta(days=1)
        return t.timestamp()
    if s.startswith("tomorrow"):
        rest = s.removeprefix("tomorrow").strip().removeprefix("at").strip() or "9:00"
        t = parse_when(rest, now)
        base_tomorrow = (dt.datetime.fromtimestamp(now) + dt.timedelta(days=1)).date()
        d = dt.datetime.fromtimestamp(t)
        return dt.datetime.combine(base_tomorrow, d.time()).timestamp()
    return dt.datetime.fromisoformat(when.strip()).timestamp()


def google_briefing() -> list[str]:
    """Today's calendar and the unread count, when Gmail/Calendar are connected (2.18). Never fails the briefing."""
    try:
        from jarvis.integrations import google
        from jarvis.integrations.mail_calendar import event_line

        if not google.connected():
            return []
        now = dt.datetime.now().astimezone()
        end = now.replace(hour=23, minute=59, second=0, microsecond=0)
        ev = google.api("GET", f"{google.CALENDAR}/calendars/primary/events",
                        {"timeMin": now.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                         "orderBy": "startTime", "maxResults": 10})
        items = [e for e in ev.get("items") or [] if e.get("status") != "cancelled"]
        unread = google.api("GET", f"{google.GMAIL}/labels/INBOX").get("messagesUnread", 0)
        out = [("Calendar today: " + "; ".join(event_line(e).split(" [id")[0] for e in items)) if items
               else "Calendar: nothing else today."]
        out.append(f"Unread emails in your inbox: {unread}.")
        return out
    except Exception as e:  # noqa: BLE001
        return [f"(Gmail/Calendar unavailable: {str(e)[:100]})"]


def briefing_text(services) -> str:
    now = dt.datetime.now()
    st = system_info.snapshot()
    lines = [f"Briefing for {now:%A, %d %B %Y, %H:%M}."]
    sysline = f"System: CPU {st.cpu:.0f}%, RAM {st.ram_used_gb:.1f}/{st.ram_total_gb:.1f} GB"
    if st.gpu_name:
        sysline += f", GPU {st.gpu_util:.0f}% ({st.vram_used_gb:.1f}/{st.vram_total_gb:.1f} GB VRAM)"
    if st.battery is not None:
        sysline += f", battery {st.battery:.0f}%{' (charging)' if st.plugged else ''}"
    lines.append(sysline + ".")
    todos = services.store.list_todos()
    lines.append(f"Open to-dos: {len(todos)}" + (": " + "; ".join(t["title"] for t in todos[:6]) if todos else "."))
    if services.scheduler:
        end = dt.datetime.combine(now.date(), dt.time(23, 59)).timestamp()
        today = [s for s in services.scheduler.list() if s["next_run"] and s["next_run"] <= end and s["action"] == "reminder"]
        if today:
            lines.append("Reminders today: " + "; ".join(
                f"{dt.datetime.fromtimestamp(s['next_run']):%H:%M} {s['payload'].get('text', '')}" for s in today))
    projects = [p for p in services.store.list_projects() if p["status"] == "active"]
    if projects:
        lines.append("Active projects: " + ", ".join(p["name"] for p in projects[:6]) + ".")
    lines += google_briefing()
    pending = services.store.list_memories(approved=False)
    if pending:
        lines.append(f"{len(pending)} memory suggestion(s) await your review.")
    if services.tasks:
        bad = [t for t in services.tasks.tasks.values() if t.status in ("failed", "unverified", "interrupted")
               and (t.finished or t.updated) > time.time() - 86400]
        if bad:
            lines.append(f"{len(bad)} task(s) in the last 24h need attention: " + "; ".join(t.title for t in bad[:4]) + ".")
    return "\n".join(lines)


def full_briefing(services) -> str:
    """The V2.10 briefing (proactive engine); the basic one above if that fails for any reason."""
    try:
        from jarvis.proactive.engine import get_proactive

        return get_proactive(services).briefing()
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("full briefing failed; using the basic one")
        return briefing_text(services)


def register(reg: ToolRegistry) -> None:
    @tool(reg, "set_reminder", "Schedule a reminder notification (spoken if voice is on).",
          {"text": {"type": "string"}, "when": {"type": "string", "description": "e.g. 'in 10 minutes', '14:30', 'tomorrow 9:00', ISO datetime"}},
          ["text", "when"], risk=Risk.WRITE)
    def set_reminder(ctx: ToolContext, text: str, when: str) -> ToolResult:
        try:
            ts = parse_when(when)
        except ValueError:
            return ToolResult(False, f"Could not understand time '{when}'", recoverable=True)
        sid = ctx.services.scheduler.at(ts, "reminder", {"text": text})
        ok = any(s["id"] == sid for s in ctx.services.scheduler.list())
        return ToolResult(True, f"Reminder set for {dt.datetime.fromtimestamp(ts):%a %d %b %H:%M}: {text}", {"id": sid}, ok,
                          "schedule stored")

    @tool(reg, "schedule_daily_briefing", "Deliver the daily briefing every day at a time (HH:MM).",
          {"time": {"type": "string"}}, ["time"], risk=Risk.WRITE)
    def schedule_daily_briefing(ctx: ToolContext, time: str) -> ToolResult:  # noqa: A002
        if not re.match(r"^\d{1,2}:\d{2}$", time):
            return ToolResult(False, "Use HH:MM", recoverable=True)
        sid = ctx.services.scheduler.daily(time, "briefing", {})
        return ToolResult(True, f"Daily briefing scheduled at {time}", {"id": sid}, True, "schedule stored")

    @tool(reg, "list_schedules", "List scheduled reminders and recurring jobs.")
    def list_schedules(ctx: ToolContext) -> ToolResult:
        rows = ctx.services.scheduler.list()
        if not rows:
            return ToolResult(True, "Nothing scheduled.")
        return ToolResult(True, "\n".join(
            f"{r['id']}: {r['action']} ({r['kind']} {r['spec'] if r['kind'] != 'once' else ''}) next "
            f"{dt.datetime.fromtimestamp(r['next_run']):%a %d %b %H:%M} {r['payload'].get('text', '')}" for r in rows))

    @tool(reg, "cancel_schedule", "Cancel a scheduled job by id.", {"id": {"type": "string"}}, ["id"], risk=Risk.WRITE)
    def cancel_schedule(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
        ok = ctx.services.scheduler.cancel(id)
        return ToolResult(ok, "Cancelled" if ok else "No such schedule", {}, ok if ok else None, "schedule disabled")

    @tool(reg, "daily_briefing", "Produce the daily briefing: today's reminders and to-dos, what needs attention, "
          "project progress, business and paper-trading figures from records, recent warnings, suggestions.")
    def daily_briefing(ctx: ToolContext) -> ToolResult:
        return ToolResult(True, full_briefing(ctx.services))

    @tool(reg, "system_status", "Current CPU, RAM, GPU/VRAM, battery.")
    def system_status(ctx: ToolContext) -> ToolResult:
        st = system_info.snapshot()
        return ToolResult(True, str(st.__dict__))


def register_monitor_tools(reg: ToolRegistry) -> None:
    """Watchers only observe and notify; creating one is a low-risk WRITE."""

    def _mon(ctx: ToolContext):
        return ctx.services.extras["monitor"]

    @tool(reg, "watch_process", "Notify the user when a running program finishes (e.g. a render, export, installer).",
          {"process": {"type": "string", "description": "The process's executable name or numeric PID, exactly as given by the user"}},
          ["process"], risk=Risk.WRITE)
    def watch_process(ctx: ToolContext, process: str) -> ToolResult:
        import psutil

        target = process.strip()
        try:
            real = psutil.Process(int(target)).name() if target.isdigit() else target
        except psutil.Error:
            real = target
        # The label always comes from the real process, never from the model, so notifications can't mislabel it.
        label = f"{real} (PID {target})" if target.isdigit() else real
        try:
            wid = _mon(ctx).add_watcher("process_exit", target, label)
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        ok = any(w["id"] == wid for w in _mon(ctx).list_watchers())
        return ToolResult(True, f"Watching {process}; I'll notify you when it finishes (watcher {wid}).", {"id": wid}, ok, "watcher stored")

    @tool(reg, "watch_download", "Notify the user when a file finishes downloading/being written (size stops changing).",
          {"path": {"type": "string"}, "label": {"type": "string"}}, ["path"], risk=Risk.WRITE)
    def watch_download(ctx: ToolContext, path: str, label: str = "") -> ToolResult:
        from jarvis.computer.files import resolve

        p = str(resolve(path))
        wid = _mon(ctx).add_watcher("file_ready", p, label or f"File {p}")
        return ToolResult(True, f"Watching {p}; I'll tell you when it's complete (watcher {wid}).", {"id": wid}, True, "watcher stored")

    @tool(reg, "watch_folder", "Notify the user when new files appear in a folder (e.g. Downloads, render output).",
          {"path": {"type": "string"}, "label": {"type": "string"}}, ["path"], risk=Risk.WRITE)
    def watch_folder(ctx: ToolContext, path: str, label: str = "") -> ToolResult:
        from jarvis.computer.files import resolve

        p = str(resolve(path))
        try:
            wid = _mon(ctx).add_watcher("folder_new_files", p, label or f"Folder {p}")
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        return ToolResult(True, f"Watching {p} for new files (watcher {wid}).", {"id": wid}, True, "watcher stored")

    @tool(reg, "list_watchers", "List active watchers (processes, downloads, folders).")
    def list_watchers(ctx: ToolContext) -> ToolResult:
        rows = _mon(ctx).list_watchers()
        if not rows:
            return ToolResult(True, "No active watchers.")
        return ToolResult(True, "\n".join(f"{w['id']}: {w['kind']} - {w['label']}" for w in rows))

    @tool(reg, "cancel_watcher", "Stop a watcher by id.", {"id": {"type": "string"}}, ["id"], risk=Risk.WRITE)
    def cancel_watcher(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
        ok = _mon(ctx).cancel_watcher(id)
        return ToolResult(ok, "Watcher cancelled" if ok else "No such active watcher", {}, ok if ok else None, "watcher disabled")

    @tool(reg, "health_check", "Full JARVIS/PC health report: AI core, CPU/RAM/VRAM/disk/battery, services, audit integrity.")
    def health_check(ctx: ToolContext) -> ToolResult:
        checks = _mon(ctx).health_report()
        bad = [c for c in checks if not c.ok]
        lines = [f"{'OK ' if c.ok else '!! '} {c.name}: {c.detail}" for c in checks]
        head = "All systems nominal." if not bad else f"{len(bad)} issue(s) need attention."
        return ToolResult(True, head + "\n" + "\n".join(lines))
