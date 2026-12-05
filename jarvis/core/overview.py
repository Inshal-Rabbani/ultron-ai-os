"""Command-center overview (V2.11): one read-only snapshot of every subsystem, from stored records only.

Each section is computed separately: a failing section is reported as unavailable and the rest still come. Nothing
here changes anything, calls a language model or goes to the network (no prices are fetched: paper-trading equity
is the last stored valuation, with its time).

A section is {"title", "page", "status", "headline", "lines"} where status is ok | idle | attention | warning.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import time
from typing import TYPE_CHECKING, Callable

from jarvis.core.tools import Risk, ToolContext, ToolResult, tool

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

DAY = 86400
STATUS_ORDER = {"idle": 0, "ok": 1, "attention": 2, "warning": 3}


def _sec(title: str, page: str, status: str, headline: str, lines: list[str] | None = None) -> dict:
    return {"title": title, "page": page, "status": status, "headline": headline, "lines": list(lines or [])}


def _table(s: "Services", name: str) -> bool:
    return bool(s.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def _ago(ts: float | None, now: float) -> str:
    if not ts:
        return "never"
    d = now - ts
    if d < 90:
        return "just now"
    if d < 3600:
        return f"{d / 60:.0f} min ago"
    if d < DAY:
        return f"{d / 3600:.0f} h ago"
    return f"{d / DAY:.0f} days ago"


def _short(text: str, n: int = 70) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


# -- sections ---------------------------------------------------------------------------------------------
def tasks(s: "Services", now: float) -> dict:
    active = s.tasks.active() if s.tasks else []
    lines = []
    for t in active[:4]:
        steps = t.steps or []
        done = sum(1 for x in steps if x.status in ("done", "skipped"))
        cur = next((x for x in steps if x.status == "running"), None)
        prog = f" · step {min(done + 1, len(steps))}/{len(steps)}" if steps else ""
        lines.append(f"{t.status.upper()} {_short(t.title, 48)} ({t.agent}){prog}"
                     + (f": {_short(cur.description, 40)}" if cur else ""))
    if len(active) > 4:
        lines.append(f"…and {len(active) - 4} more")
    rows = s.store.query("SELECT status, COUNT(*) AS n FROM tasks WHERE updated>? GROUP BY status", (now - DAY,))
    by = {r["status"]: r["n"] for r in rows}
    failed = by.get("failed", 0) + by.get("interrupted", 0)
    lines.append(f"Last 24 h: {by.get('completed', 0)} completed, {by.get('unverified', 0)} unverified, "
                 f"{failed} failed or interrupted, {by.get('cancelled', 0)} cancelled")
    waiting = 0
    if s.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='objectives'"):
        objs = {r["status"]: r["n"] for r in s.store.query("SELECT status, COUNT(*) AS n FROM objectives "
                                                            "WHERE status IN ('running','queued','waiting','paused') "
                                                            "GROUP BY status")}
        waiting = objs.get("waiting", 0) + objs.get("paused", 0)
        if objs:
            lines.append("Objectives: " + ", ".join(f"{n} {k}" for k, n in sorted(objs.items())))
    head = f"{len(active)} running" if active else "No active tasks"
    status = "ok" if active else "idle"
    if waiting:
        status = "attention"
    if failed:
        status = "attention"
    return _sec("Tasks", "Tasks", status, head, lines)


def agents(s: "Services", now: float) -> dict:
    rows = s.store.query("SELECT agent, kind, text, ts FROM agent_activity WHERE kind!='tool_done' "
                         "ORDER BY id DESC LIMIT 5")
    busy = {r["agent"] for r in s.store.query("SELECT DISTINCT agent FROM agent_activity WHERE ts>?", (now - 120,))}
    lines = [f"{dt.datetime.fromtimestamp(r['ts']):%H:%M} {r['agent']} {r['kind']}: {_short(r['text'], 48)}"
             for r in rows]
    denied = sum(1 for r in rows if r["kind"] == "denied")
    head = f"{len(busy)} agent(s) active in the last 2 min" if busy else \
        ("Last activity " + _ago(rows[0]["ts"], now) if rows else "No agent activity yet")
    return _sec("Live agents", "Agents", "attention" if denied else "ok" if busy else "idle", head, lines)


def learning(s: "Services", now: float) -> dict:
    if not _table(s, "skills"):
        return _sec("Learning", "Skills", "idle", "No skills learned yet",
                    ["Say 'learn <topic>' to start a learning session."])
    from jarvis.learning.library import STAGES

    running = s.store.query("SELECT objective, stage, updated FROM learning_sessions WHERE status='running' "
                            "ORDER BY updated DESC")
    lines = []
    for r in running[:3]:
        i = STAGES.index(r["stage"]) + 1 if r["stage"] in STAGES else 0
        lines.append(f"Learning: {_short(r['objective'], 46)}, stage {r['stage']}"
                     + (f" ({i}/{len(STAGES)})" if i else "") + f", updated {_ago(r['updated'], now)}")
    skills = s.store.query("SELECT s.name, s.enabled, s.approved_version, s.needs_review, v.stage, v.confidence "
                           "FROM skills s LEFT JOIN skill_versions v ON v.skill_id=s.id AND v.version=s.current_version")
    if skills:
        counts = {st: 0 for st in STAGES}
        for r in skills:
            counts[r["stage"] if r["stage"] in counts else STAGES[0]] += 1
        lines.append("Library by stage: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
        approved = sum(1 for r in skills if r["approved_version"])
        review = [r["name"] for r in skills if r["needs_review"] and r["enabled"]]
        lines.append(f"{approved} approved for use, {sum(1 for r in skills if not r['enabled'])} disabled")
        if review:
            lines.append(f"Needs re-checking: {', '.join(review[:3])}" + (" …" if len(review) > 3 else ""))
    recent = s.store.query("SELECT objective, status, updated FROM learning_sessions WHERE status!='running' "
                           "ORDER BY updated DESC LIMIT 1")
    if recent:
        r = recent[0]
        lines.append(f"Last session: {_short(r['objective'], 40)} ({r['status']}, {_ago(r['updated'], now)})")
    head = (f"{len(running)} learning session(s) running" if running else
            f"{len(skills)} skill(s) in the library" if skills else "No skills learned yet")
    status = "attention" if skills and any(r["needs_review"] and r["enabled"] for r in skills) else \
        "ok" if running or skills else "idle"
    return _sec("Learning", "Skills", status, head, lines)


def research(s: "Services", now: float) -> dict:
    if not _table(s, "research_reports"):
        return _sec("Research", "Research", "idle", "No research yet", ["Say 'research <question>'."])
    running = s.store.query("SELECT question, created FROM research_reports WHERE status='running' "
                            "ORDER BY created DESC")
    recent = s.store.query("SELECT question, status, flags, created FROM research_reports WHERE status!='running' "
                           "ORDER BY created DESC LIMIT 3")
    lines = [f"Running: {_short(r['question'], 56)} (started {_ago(r['created'], now)})" for r in running[:2]]
    for r in recent:
        n = len(json.loads(r["flags"] or "[]"))
        lines.append(f"{r['status']}: {_short(r['question'], 50)}, {_ago(r['created'], now)}"
                     + (f" · {n} staleness flag(s)" if n else ""))
    total = s.store.query("SELECT COUNT(*) AS n FROM research_reports")[0]["n"]
    head = f"{len(running)} running" if running else f"{total} report(s)" if total else "No research yet"
    flagged = any(json.loads(r["flags"] or "[]") for r in recent)
    return _sec("Research", "Research", "attention" if flagged else "ok" if total else "idle", head, lines)


def business(s: "Services", now: float) -> dict:
    if not _table(s, "biz_businesses") or not s.store.query("SELECT 1 FROM biz_businesses LIMIT 1"):
        return _sec("Business", "Business", "idle", "No business set up",
                    ["Add one on the Business page; figures come only from your records."])
    from jarvis.business.money import fmt
    from jarvis.business.service import get_business

    svc = get_business(s)
    lines, pending, low = [], 0, []
    for b in svc.ledger.businesses()[:3]:
        r = svc.report("this_month", b["id"], compare=False)["summary"]
        cur = r["currency"]
        if r["rows"]:
            lines.append(f"{b['name']} this month: income {fmt(r['income'], cur)}, expenses {fmt(r['expense'], cur)},"
                         f" profit {fmt(r['profit'], cur)} ({r['rows']} confirmed)")
        else:
            lines.append(f"{b['name']}: nothing recorded this month")
        pending += r["pending"]
        low += r["low_stock"]
    if pending:
        lines.append(f"{pending} transaction(s) await your approval")
    if low:
        lines.append("Low stock: " + ", ".join(low[:4]) + (" …" if len(low) > 4 else ""))
    lines.append("Figures from your confirmed records only")
    head = f"{len(svc.ledger.businesses())} business(es)"
    return _sec("Business", "Business", "attention" if pending or low else "ok", head, lines)


def _trading_db(s: "Services"):
    from pathlib import Path

    path = str(getattr(s.store, "path", ":memory:"))
    if path == ":memory:":
        return None
    p = Path(path).with_name("trading.db")
    return p if p.exists() else None


def trading(s: "Services", now: float) -> dict:
    """Read straight from trading.db (read-only): opening the lab isn't needed and no prices are fetched."""
    title = "Trading · paper"
    p = _trading_db(s)
    if p is None:
        return _sec(title, "Trading", "idle", "Not used yet", ["Simulation only: no real orders exist."])
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    try:
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        halt = ""
        if "lab_settings" in have:
            r = con.execute("SELECT value FROM lab_settings WHERE key='halt'").fetchone()
            halt = r[0] if r else ""
        lines, halted_accts = [], 0
        accts = con.execute("SELECT * FROM paper_accounts ORDER BY created").fetchall() \
            if "paper_accounts" in have else []
        for a in accts[:3]:
            eq = con.execute("SELECT equity, ts FROM equity WHERE account_id=? ORDER BY ts DESC LIMIT 1",
                             (a["id"],)).fetchone() if "equity" in have else None
            npos = con.execute("SELECT COUNT(*) FROM paper_positions WHERE account_id=?", (a["id"],)).fetchone()[0]
            if eq:
                chg = (eq["equity"] - a["start_cash"]) / a["start_cash"] * 100 if a["start_cash"] else 0.0
                val = (f"equity {eq['equity']:,.2f} {a['currency']} ({chg:+.2f}% since start), "
                       f"valued {_ago(eq['ts'], now)}")
            else:
                val = f"cash {a['cash']:,.2f} {a['currency']} (not valued yet)"
            lines.append(f"{a['name']}: {val}, {npos} open position(s)" + (" · HALTED" if a["halted"] else ""))
            halted_accts += bool(a["halted"])
        bots = con.execute("SELECT enabled, COUNT(*) FROM bots GROUP BY enabled").fetchall() if "bots" in have else []
        on = sum(r[1] for r in bots if r[0])
        off = sum(r[1] for r in bots if not r[0])
        alerts = con.execute("SELECT COUNT(*) FROM alerts WHERE active=1").fetchone()[0] if "alerts" in have else 0
        lines.append(f"Bots: {on} running, {off} stopped · {alerts} active price alert(s)")
    finally:
        con.close()
    if halt:
        lines.insert(0, f"KILL SWITCH ON: {halt}")
    head = f"{len(accts)} paper account(s)" if accts else "No paper accounts"
    status = "warning" if halt or halted_accts else "ok" if accts else "idle"
    lines.append("Simulation only: no real orders exist.")
    return _sec(title, "Trading", status, head, lines)


def memory(s: "Services", now: float) -> dict:
    from jarvis.memory.domains import DOMAINS

    rows = s.store.query("SELECT domain, approved, COUNT(*) AS n FROM memories GROUP BY domain, approved")
    approved = sum(r["n"] for r in rows if r["approved"])
    pending = sum(r["n"] for r in rows if not r["approved"])
    per: dict[str, int] = {}
    for r in rows:
        if r["approved"]:
            per[r["domain"] or "general"] = per.get(r["domain"] or "general", 0) + r["n"]
    lines = []
    if per:
        top = sorted(per.items(), key=lambda kv: -kv[1])[:5]
        lines.append("By domain: " + ", ".join(f"{DOMAINS.get(k, k)} {v}" for k, v in top))
    if _table(s, "embeddings"):
        n = s.store.query("SELECT COUNT(*) AS n FROM embeddings")[0]["n"]
        on = bool(s.settings.get("memory.semantic", True))
        lines.append(f"Semantic index: {n} item(s) embedded" + ("" if on else " (semantic search off in settings)"))
    projects = [p for p in s.store.list_projects() if p["status"] == "active"]
    todos = s.store.list_todos()
    lines.append(f"{len(projects)} active project(s), {len(todos)} open to-do(s)")
    if pending:
        lines.append(f"{pending} suggestion(s) await your approval")
    return _sec("Memory", "Memory", "attention" if pending else "ok" if approved else "idle",
                f"{approved} approved item(s)", lines)


def health(s: "Services", now: float) -> dict:
    lines = []
    status = "ok"
    warn = s.store.query("SELECT level, text, ts FROM alerts WHERE ts>? AND level IN ('warning','critical') "
                         "ORDER BY id DESC", (now - DAY,))
    if warn:
        status = "warning" if any(r["level"] == "critical" for r in warn) else "attention"
        lines.append(f"{len(warn)} warning(s) in 24 h; latest: {_short(warn[0]['text'], 60)}")
    if _table(s, "health_reports"):
        rep = s.store.query("SELECT summary, issues, created FROM health_reports ORDER BY created DESC LIMIT 1")
        if rep:
            issues = json.loads(rep[0]["issues"] or "[]")
            high = sum(1 for i in issues if i.get("severity") == "high")
            lines.append(f"Self check {_ago(rep[0]['created'], now)}: {len(issues)} issue(s)"
                         + (f", {high} high" if high else ""))
            if high and status == "ok":
                status = "attention"
        else:
            lines.append("No self check has run yet")
    if _table(s, "improvements"):
        ready = s.store.query("SELECT COUNT(*) AS n FROM improvements WHERE status='ready'")[0]["n"]
        if ready:
            lines.append(f"{ready} improvement(s) ready for your review")
            if status == "ok":
                status = "attention"
    fails = s.store.query("SELECT action, failures FROM schedules WHERE enabled=1 AND failures>0") \
        if "failures" in {r["name"] for r in s.store.query("PRAGMA table_info(schedules)")} else []
    if fails:
        lines.append("Failing schedules: " + ", ".join(f"{r['action']} ×{r['failures']}" for r in fails[:3]))
        status = "warning" if status != "warning" else status
    jobs = len(s.scheduler.list()) if s.scheduler else 0
    th = getattr(s.monitor, "_thread", None)
    lines.append(f"Scheduler: {jobs} job(s); monitor {'running' if th is not None and th.is_alive() else 'stopped'}")
    head = {"ok": "All checks normal", "attention": "Something to review", "warning": "Needs attention"}[status]
    return _sec("Health", "Improvements", status, head, lines)


def security(s: "Services", now: float) -> dict:
    sec = s.security
    pending = len(sec.pending_ids())
    rows = s.store.query("SELECT decision, COUNT(*) AS n FROM audit_log WHERE ts>? GROUP BY decision", (now - DAY,))
    by = {r["decision"]: r["n"] for r in rows}
    lines = ["Policy: " + ", ".join(f"{r.value} {p.value}" for r, p in sec.risk_policy.items())]
    if sec.tool_policy:
        lines.append(f"{len(sec.tool_policy)} per-tool override(s)")
    lines.append(f"Last 24 h: {by.get('auto-allowed', 0)} allowed, {by.get('approved', 0)} approved by you, "
                 f"{by.get('rejected', 0) + by.get('denied-by-policy', 0)} denied, {by.get('flagged', 0)} flagged")
    if pending:
        lines.insert(0, f"{pending} approval request(s) waiting for you")
    if sec.stopped:
        head, status = "EMERGENCY STOP ENGAGED", "warning"
    else:
        head = "Security gate armed"
        status = "attention" if pending or by.get("flagged") else "ok"
    return _sec("Security", "Permissions", status, head, lines)


def insights(s: "Services", now: float) -> dict:
    from jarvis.proactive.engine import get_proactive
    from jarvis.proactive.insights import LEVELS

    open_ = get_proactive(s).insights.list("open")
    needs = sorted((i for i in open_ if LEVELS[i["level"]] >= 1), key=lambda i: -LEVELS[i["level"]])
    lines = [f"{i['level'].upper()} {_short(i['title'], 60)} [{i['id']}]" for i in needs[:4]]
    ideas = len(open_) - len(needs)
    if ideas:
        lines.append(f"{ideas} suggestion(s)")
    status = "warning" if any(i["level"] == "warning" for i in needs) else "attention" if needs else \
        "ok" if open_ else "idle"
    head = f"{len(needs)} need attention" if needs else "Nothing needs your attention"
    return _sec("Insights", "Insights", status, head, lines)


SECTIONS: dict[str, Callable[["Services", float], dict]] = {
    "tasks": tasks, "agents": agents, "insights": insights, "learning": learning, "research": research,
    "memory": memory, "business": business, "trading": trading, "health": health, "security": security,
}
TITLES = {"tasks": ("Tasks", "Tasks"), "agents": ("Live agents", "Agents"),
          "insights": ("Insights", "Insights"), "learning": ("Learning", "Skills"),
          "research": ("Research", "Research"), "memory": ("Memory", "Memory"), "business": ("Business", "Business"),
          "trading": ("Trading · paper", "Trading"), "health": ("Health", "Improvements"),
          "security": ("Security", "Permissions")}


def snapshot(s: "Services", now: float | None = None, only: list[str] | None = None) -> dict:
    now = now or time.time()
    out: dict[str, dict] = {}
    t0 = time.perf_counter()
    for name, fn in SECTIONS.items():
        if only and name not in only:
            continue
        try:
            out[name] = fn(s, now)
        except Exception as e:  # noqa: BLE001  (one broken subsystem must not hide the others)
            log.exception("overview section %s failed", name)
            title, page = TITLES[name]
            out[name] = _sec(title, page, "warning", "Unavailable", [f"{type(e).__name__}: {_short(str(e), 120)}"])
    return {"ts": now, "sections": out, "stopped": bool(s.security.stopped),
            "ms": round((time.perf_counter() - t0) * 1000)}


def text(snap: dict) -> str:
    when = dt.datetime.fromtimestamp(snap["ts"])
    parts = [f"Command center, {when:%A %d %B %H:%M}." + (" EMERGENCY STOP IS ENGAGED." if snap["stopped"] else "")]
    for sec in snap["sections"].values():
        flag = {"warning": " [!]", "attention": " [*]"}.get(sec["status"], "")
        parts.append(f"\n{sec['title']}{flag}: {sec['headline']}")
        parts += [f"- {ln}" for ln in sec["lines"]]
    return "\n".join(parts)


def register(reg) -> None:
    @tool(reg, "system_overview",
          "Command-center overview of JARVIS: running tasks, agent activity, insights, learning and skills, "
          "research, memory, business figures (from confirmed records), paper trading (simulated), system health "
          "and security. Read-only; from stored records only.",
          {"sections": {"type": "array", "items": {"type": "string", "enum": list(SECTIONS)},
                        "description": "Only these sections (default: all)"}},
          risk=Risk.READ)
    def system_overview(ctx: ToolContext, sections: list[str] | None = None) -> ToolResult:
        snap = snapshot(ctx.services, only=[x for x in (sections or []) if x in SECTIONS] or None)
        return ToolResult(True, text(snap), data=snap, verified=True,
                          verification="read from the stored records just now")
