"""The daily briefing: one deterministic text from stored records and the latest scan (no AI, no invented figures)."""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import TYPE_CHECKING

from jarvis.proactive import detectors
from jarvis.proactive.insights import LEVELS

if TYPE_CHECKING:
    from jarvis.proactive.engine import ProactiveEngine

log = logging.getLogger(__name__)


def _section(title: str, body: str) -> str:
    return f"\n{title}\n{body}" if body.strip() else ""


def _system_line() -> str:
    from jarvis.core import system_info

    st = system_info.snapshot()
    line = f"System: CPU {st.cpu:.0f}%, RAM {st.ram_used_gb:.1f}/{st.ram_total_gb:.1f} GB"
    if st.gpu_name:
        line += f", GPU {st.gpu_util:.0f}% ({st.vram_used_gb:.1f}/{st.vram_total_gb:.1f} GB VRAM)"
    if st.battery is not None:
        line += f", battery {st.battery:.0f}%{' (charging)' if st.plugged else ''}"
    return line + "."


def _today(eng: "ProactiveEngine", now: float) -> str:
    s = eng.s
    lines = []
    end = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time(23, 59, 59)).timestamp()
    if s.scheduler:
        rem = [r for r in s.scheduler.list() if r["action"] == "reminder" and r["next_run"] and r["next_run"] <= end]
        lines += [f"- {dt.datetime.fromtimestamp(r['next_run']):%H:%M} reminder: {r['payload'].get('text', '')}"
                  for r in rem[:8]]
    todos = s.store.list_todos()
    due = [t for t in todos if t["due"] and t["due"] <= end]
    lines += [f"- {'OVERDUE ' if t['due'] < now else ''}{t['title']}"
              f" ({dt.datetime.fromtimestamp(t['due']):%d %b %H:%M})" for t in due[:8]]
    rest = len(todos) - len(due)
    if rest:
        lines.append(f"- {rest} other open to-do(s)" + (": " + "; ".join(t["title"] for t in todos if t not in due)[:200]
                                                         if rest <= 4 else ""))
    return "\n".join(lines)


def _business(eng: "ProactiveEngine") -> str:
    s = eng.s
    if not detectors._table(s, "biz_transactions") or not s.store.query(
            "SELECT 1 FROM biz_transactions WHERE status='confirmed' LIMIT 1"):
        return ""
    from jarvis.business.service import get_business

    svc = get_business(s)
    out = []
    for b in svc.ledger.businesses():
        r = svc.report("this_month", b["id"])
        if r["summary"]["rows"] or (r["previous"] or {}).get("rows"):
            out.append(r["text"])
            continue
        last = s.store.query("SELECT MAX(date) AS d FROM biz_transactions WHERE business_id=? AND "
                             "status='confirmed'", (b["id"],))[0]["d"]
        if last:
            out.append(f"{b['name']}: nothing recorded this month (last confirmed transaction {last}).")
    return "\n\n".join(out)


def _trading(eng: "ProactiveEngine") -> str:
    s = eng.s
    lab = s.extras.get("trading_lab")
    if lab is None and detectors._trading_db(s) is None:
        return ""
    if lab is None:
        from jarvis.trading.lab import get_lab

        lab = get_lab(s)
    lines = []
    for a in lab.broker.accounts():
        if not lab.broker.orders(a["id"]):
            continue
        try:   # stored prices only: the briefing doesn't go to the network
            lines.append(lab.broker.performance_text(a["id"], live=False).split("\n")[0])
        except Exception as e:  # noqa: BLE001
            lines.append(f"{a['name']}: can't value it right now ({e})")
    return "\n".join(f"- {x}" for x in lines)


def _alerts(eng: "ProactiveEngine", now: float) -> str:
    rows = eng.s.store.query("SELECT level, text FROM alerts WHERE ts>? AND level!='info' ORDER BY id DESC LIMIT 5",
                             (now - 86400,))
    return "\n".join(f"- {r['text'][:160]}" for r in rows)


def build(eng: "ProactiveEngine", now: float | None = None) -> str:
    now = now or time.time()
    parts = [f"Briefing for {dt.datetime.fromtimestamp(now):%A, %d %B %Y, %H:%M}."]
    try:
        parts.append(_system_line())
    except Exception:  # noqa: BLE001
        log.exception("system line failed")
    open_ = eng.insights.list("open")
    needs = [i for i in open_ if LEVELS[i["level"]] >= 1]
    ideas = [i for i in open_ if LEVELS[i["level"]] == 0]
    sections = [
        ("Today", lambda: _today(eng, now)),
        ("Needs your attention", lambda: "\n".join(
            f"- {i['title']} [{i['id']}]" for i in needs[:10]) + (f"\n- …and {len(needs) - 10} more" if len(needs) > 10
                                                                   else "")),
        ("Projects", lambda: detectors.progress_text(detectors.project_progress(eng.s, now), now)
            if eng.s.store.list_projects() else ""),
        ("Business (from your confirmed records)", lambda: _business(eng)),
        ("Paper trading (simulated)", lambda: _trading(eng)),
        ("Warnings in the last 24 hours", lambda: _alerts(eng, now)),
        ("Suggestions", lambda: "\n".join(f"- {i['title']} [{i['id']}]" + (
            f": say 'accept insight {i['id']}' to {i['action']['label'].lower()}" if i["action"] else "")
                                          for i in ideas[:6])),
    ]
    for title, fn in sections:
        try:
            parts.append(_section(title, fn()))
        except Exception as e:  # noqa: BLE001  (a broken section is named, the rest of the briefing still comes)
            log.exception("briefing section %s failed", title)
            parts.append(_section(title, f"- unavailable ({type(e).__name__})"))
    if not needs and not ideas:
        parts.append("\nNothing needs your attention.")
    elif needs or ideas:
        parts.append("\nSay 'dismiss insight <id>', 'snooze insight <id>' or 'accept insight <id>'.")
    quiet = eng.why_quiet(now)
    if quiet and quiet != "notifications are off":
        parts.append(f"(Notifications are paused: {quiet}.)")
    return "\n".join(p for p in parts if p)
