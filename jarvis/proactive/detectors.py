"""Read-only detectors. Each returns insights built only from stored records and live checks: no AI, no guesses.

Every detector is run separately (a failing one is reported and skipped), and none of them changes anything.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from jarvis.proactive.insights import insight

if TYPE_CHECKING:
    from jarvis.core.services import Services

DAY = 86400


def _ago(ts: float | None, now: float) -> str:
    if not ts:
        return "never"
    d = (now - ts) / DAY
    if d < 1:
        return "today" if dt.date.fromtimestamp(ts) == dt.date.fromtimestamp(now) else "yesterday"
    return f"{d:.0f} days ago"


def _date(ts: float | None) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d %b %Y") if ts else "never"


def _table(s: "Services", name: str) -> bool:
    return bool(s.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


# -- projects -------------------------------------------------------------------------------------------------
def project_progress(s: "Services", now: float | None = None) -> list[dict]:
    """Per active/paused project: to-dos done/open/overdue, notes in the last 7 days, last activity and what it was."""
    now = now or time.time()
    out = []
    tasks = s.store.query("SELECT title, updated FROM tasks WHERE updated>? ORDER BY updated DESC", (now - 90 * DAY,))
    for p in s.store.list_projects():
        if p["status"] not in ("active", "paused"):
            continue
        name = p["name"]
        todos = s.store.query("SELECT * FROM todos WHERE lower(project)=lower(?)", (name,))
        notes = s.store.project_notes(name, 200)
        events: list[tuple[float, str]] = [(p["updated"], "project updated")]
        events += [(n["ts"], f"note: {n['note'][:80]}") for n in notes[:1]]
        events += [(t["completed"], f"to-do done: {t['title'][:60]}") for t in todos if t["completed"]]
        events += [(t["created"], f"to-do added: {t['title'][:60]}") for t in todos]
        rx = re.compile(r"\b" + re.escape(name.lower()) + r"\b")
        events += [(t["updated"], f"task: {t['title'][:60]}") for t in tasks if rx.search(t["title"].lower())][:1]
        last_ts, last_what = max(events, key=lambda e: e[0] or 0)
        open_t = [t for t in todos if not t["done"]]
        out.append({
            "name": name, "status": p["status"], "description": p["description"],
            "todos_done": sum(1 for t in todos if t["done"]), "todos_open": len(open_t),
            "overdue": [t["title"] for t in open_t if t["due"] and t["due"] < now],
            "done_7d": sum(1 for t in todos if t["completed"] and t["completed"] > now - 7 * DAY),
            "notes_7d": sum(1 for n in notes if n["ts"] > now - 7 * DAY),
            "last_activity": last_ts, "last_what": last_what, "idle_days": (now - (last_ts or now)) / DAY,
            "created": p["created"],
        })
    return out


def progress_text(rows: list[dict], now: float | None = None) -> str:
    now = now or time.time()
    if not rows:
        return "No active projects. Tell me about one ('update project X: …') and I'll track it."
    lines = []
    for r in rows:
        total = r["todos_done"] + r["todos_open"]
        bits = [f"{r['todos_done']}/{total} to-dos done" if total else "no to-dos"]
        if r["done_7d"]:
            bits.append(f"{r['done_7d']} done this week")
        if r["notes_7d"]:
            bits.append(f"{r['notes_7d']} note(s) this week")
        if r["overdue"]:
            bits.append(f"{len(r['overdue'])} overdue")
        bits.append(f"last activity {_ago(r['last_activity'], now)} ({r['last_what']})")
        lines.append(f"- {r['name']}" + (" [paused]" if r["status"] == "paused" else "") + ": " + ", ".join(bits))
    return "\n".join(lines)


def projects(s: "Services", now: float, cfg: dict) -> list[dict]:
    stale = float(cfg.get("project_stale_days", 7))
    out = []
    for r in project_progress(s, now):
        if r["status"] != "active" or r["idle_days"] < stale:
            continue
        level = "attention" if r["idle_days"] < stale * 3 else "info"     # long-dormant: just a gentle note
        out.append(insight(
            "projects", f"stalled:{r['name'].lower()}", level,
            f"Project '{r['name']}' has had no activity for {r['idle_days']:.0f} days",
            "Unfinished projects are easy to lose track of. Pick a next step, or pause the project so I stop "
            "asking.",
            f"Last activity {_date(r['last_activity'])}: {r['last_what']}. Open to-dos: {r['todos_open']}"
            + (f" ({len(r['overdue'])} overdue)" if r["overdue"] else "") + ".",
            {"kind": "next_step", "arg": r["name"], "label": "Suggest a next step"}))
    return out


# -- to-dos and today's schedule -------------------------------------------------------------------------------------
def todos(s: "Services", now: float, cfg: dict) -> list[dict]:
    out = []
    open_t = s.store.list_todos()
    overdue = [t for t in open_t if t["due"] and t["due"] < now]
    if overdue:
        ids = ",".join(str(t["id"]) for t in overdue)
        out.append(insight(
            "todos", f"overdue:{ids}", "attention", f"{len(overdue)} overdue to-do(s)",
            "Finish, reschedule or drop them.",
            "; ".join(f"{t['title']} (due {_date(t['due'])})" for t in overdue[:8])))
    end = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time(23, 59, 59)).timestamp()
    today = [t for t in open_t if t["due"] and now <= t["due"] <= end]
    if today:
        out.append(insight("todos", "today:" + ",".join(str(t["id"]) for t in today), "info",
                           f"{len(today)} to-do(s) due today",
                           evidence="; ".join(f"{t['title']} at {dt.datetime.fromtimestamp(t['due']):%H:%M}"
                                              for t in today[:8])))
    return out


# -- approved workflows: scheduled jobs and watchers ---------------------------------------------------------------
def workflows(s: "Services", now: float, cfg: dict) -> list[dict]:
    out = []
    cols = {r["name"] for r in s.store.query("PRAGMA table_info(schedules)")}
    if "failures" in cols:
        for r in s.store.query("SELECT * FROM schedules WHERE enabled=1 AND failures>0"):
            payload = json.loads(r["payload"] or "{}")
            what = payload.get("text") or r["action"]
            out.append(insight(
                "workflows", f"sched:{r['id']}", "warning" if r["failures"] >= 2 else "attention",
                f"Scheduled job '{what[:60]}' failed {r['failures']} time(s) in a row",
                "It keeps its schedule and will be tried again. If it keeps failing, cancel it (list_schedules shows "
                "its id).",
                f"Last error: {r['last_error'] or 'unknown'}; last run {_date(r['last_run'])}."))
    for r in s.store.query("SELECT * FROM watchers WHERE enabled=1"):
        state = json.loads(r["state"] or "{}")
        if state.get("error"):
            out.append(insight("workflows", f"watch:{r['id']}", "attention",
                               f"Watcher '{r['label'][:60]}' can't check its target",
                               "It stays active and will retry; cancel it if the target is gone.",
                               f"{r['kind']} on {r['target'][:120]}: {state['error'][:300]}"))
        elif now - r["created"] > float(cfg.get("watcher_stale_days", 7)) * DAY:
            out.append(insight("workflows", f"watchold:{r['id']}", "info",
                               f"Watcher '{r['label'][:60]}' has been waiting since {_date(r['created'])}",
                               "Cancel it if you no longer need it.", f"{r['kind']} on {r['target'][:120]}"))
    return out


# -- operations: health checks, failing tasks and tools, self checks -----------------------------------------------
_SKIP_UNSTARTED = {"Scheduler": "scheduler", "Monitor": "monitor"}


def operations(s: "Services", now: float, cfg: dict) -> list[dict]:
    out = []
    mon = s.monitor
    if mon is not None:
        for c in mon.health_report():
            if c.ok:
                continue
            comp = getattr(s, _SKIP_UNSTARTED.get(c.name, ""), None) if c.name in _SKIP_UNSTARTED else None
            if comp is not None and getattr(comp, "_thread", None) is None:
                continue                          # never started (tests, CLI): not a failure
            level = "warning" if c.level == "critical" else "attention"
            out.append(insight("operations", f"health:{c.name.lower()}", level, f"{c.name}: {c.detail}",
                               "From the health checks on the Monitor page.", f"{c.name} check failed: {c.detail}"))
    rows = s.store.query("SELECT id, title, status, data, updated FROM tasks WHERE updated>?", (now - 7 * DAY,))
    bad_day = [r for r in rows if r["status"] in ("failed", "unverified") and r["updated"] > now - DAY]
    if bad_day:
        out.append(insight(
            "operations", "tasks:" + ",".join(sorted(r["id"] for r in bad_day)), "attention",
            f"{len(bad_day)} task(s) failed or couldn't be verified in the last 24 hours",
            "Open the Tasks page to see where each one stopped.",
            "; ".join(f"{r['title'][:60]} ({r['status']})" for r in bad_day[:6])))
    tool_fail: Counter = Counter()
    last_err: dict[str, str] = {}
    for r in rows:
        try:
            steps = json.loads(r["data"]).get("steps", [])
        except ValueError:
            continue
        for st in steps:
            if st.get("status") == "failed" and st.get("tool"):
                tool_fail[st["tool"]] += 1
                last_err.setdefault(st["tool"], (st.get("output") or "")[:200])
    for tool_name, n in tool_fail.items():
        if n >= int(cfg.get("tool_failures", 3)):
            out.append(insight("operations", f"tool:{tool_name}", "attention",
                               f"The {tool_name} tool failed {n} times this week",
                               "A recurring failure usually has one cause: a missing app, permission or setting.",
                               f"Most recent error: {last_err[tool_name] or 'no message'}"))
    if _table(s, "health_reports"):
        rep = s.store.query("SELECT * FROM health_reports ORDER BY created DESC LIMIT 1")
        fixes: dict[str, dict] = {}
        if _table(s, "improvements"):
            for p in s.store.query("SELECT id, issue, status FROM improvements WHERE status IN ('developing','ready')"):
                fixes[json.loads(p["issue"] or "{}").get("id", "")] = p
        if rep:
            r = rep[0]
            for i in json.loads(r["issues"]):
                if i["severity"] == "high":
                    fix = fixes.get(i["id"])
                    action = ({"kind": "open", "arg": "Improvements", "label": "Review the fix"} if fix else
                              {"kind": "propose_fix", "arg": i["id"], "label": "Propose a fix"} if i.get("fixable")
                              else None)
                    out.append(insight(
                        "operations", f"issue:{i['id']}", "warning", f"Self check: {i['title']}",
                        (f"A fix is {'ready for your review' if fix['status'] == 'ready' else 'being developed'}: "
                         f"improvement {fix['id']}." if fix else i.get("suggestion") or ""),
                        (i.get("detail") or "")[:400] + (f" ({i['file']}:{i['line']})" if i.get("file") else ""),
                        action))
            age = (now - r["created"]) / DAY
            if age > float(cfg.get("self_check_days", 7)):
                out.append(insight("operations", "selfcheck:old", "info", f"Last self check was {age:.0f} days ago",
                                   evidence=f"Report from {_date(r['created'])}: {r['summary'][:200]}",
                                   action={"kind": "self_check", "label": "Run a self check"}))
    return out


# -- improvements --------------------------------------------------------------------------------------------------
def improvements(s: "Services", now: float, cfg: dict) -> list[dict]:
    out = []
    if _table(s, "improvements"):
        for r in s.store.query("SELECT * FROM improvements WHERE status='ready' ORDER BY created"):
            out.append(insight(
                "improvements", f"ready:{r['id']}", "attention", f"Improvement ready for your review: {r['title'][:120]}",
                "It was developed and tested on its own branch. Nothing changes until you approve it: review the diff "
                f"on the Improvements page, then say 'deploy improvement {r['id']}' or reject it.",
                f"Branch {r['branch']}, waiting since {_date(r['created'])}.",
                {"kind": "open", "arg": "Improvements", "label": "Open Improvements"}))
    if _table(s, "health_reports"):
        rep = s.store.query("SELECT issues, created FROM health_reports ORDER BY created DESC LIMIT 1")
        proposed = {json.loads(r["issue"] or "{}").get("id") for r in s.store.query(
            "SELECT issue FROM improvements")} if _table(s, "improvements") else set()
        if rep:
            meds = [i for i in json.loads(rep[0]["issues"]) if i["severity"] == "medium" and i.get("fixable")
                    and i["id"] not in proposed]
            for i in meds[: int(cfg.get("max_fix_suggestions", 3))]:
                out.append(insight("improvements", f"fixable:{i['id']}", "info", f"Could be fixed: {i['title'][:150]}",
                                   i.get("suggestion") or "", (i.get("detail") or "")[:300],
                                   {"kind": "propose_fix", "arg": i["id"], "label": "Propose a fix"}))
    return out


# -- skills: reviews and recommendations ------------------------------------------------------------------------------
_STOP = set("""a an the and or but if then else for to of in on at by with from into onto about over under this that
these those it its is are was were be been being do does did done have has had my me i you your we our us they them
their please can could would should will shall may might must just also very really more most some any all each
every no not yes ok okay hey hello thanks thank sure yeah buddy sir boss gonna i'm it's what's that's
jarvis what which who whom whose when where why how than too so such only own same
other new old get got make made use used using want need help tell show give find open close run start stop
check write create add list set let like one two three today tomorrow yesterday now time day week month year
file files folder thing things something anything everything lot good best""".split())


def _terms(text: str) -> set[str]:
    """Single words and the 2-3 word phrases they really form: a phrase never spans a stop word."""
    terms: set[str] = set()
    run: list[str] = []
    for raw in re.findall(r"[a-z0-9][a-z0-9+#.\-]*", text.lower()) + [""]:
        w = raw.strip(".-")
        if len(w) >= 3 and w not in _STOP and not w.isdigit():
            run.append(w)
            continue
        for n in (1, 2, 3):
            terms |= {" ".join(run[k:k + n]) for k in range(len(run) - n + 1)}
        run = []
    # single words need 4+ letters (3-letter ones only if well known, like pdf) and can't be '-ing' words
    return {t for t in terms if " " in t or (len(t) >= 4 and not t.endswith("ing")) or t in _ACRONYMS}


_ACRONYMS = set("pdf csv api sql ocr gst tax seo vpn ssh git css svg png jpg mp3 mp4 ffmpeg url dns".split())


def skill_recommendations(s: "Services", now: float | None = None, cfg: dict | None = None) -> list[dict]:
    """Topics that keep coming up in recent requests (or keep failing) and that no skill covers yet."""
    from jarvis.learning.library import SkillLibrary

    now, cfg = now or time.time(), cfg or {}
    days = float(cfg.get("skill_window_days", 30))
    rows = s.store.query("SELECT title, status, data FROM tasks WHERE updated>? AND title NOT LIKE 'Learn%'",
                         (now - days * DAY,))
    count: Counter = Counter()
    failed: Counter = Counter()
    examples: dict[str, list[str]] = defaultdict(list)
    where: dict[str, set[int]] = defaultdict(set)
    for idx, r in enumerate(rows):
        try:
            d = json.loads(r["data"])
        except ValueError:
            d = {}
        if d.get("source") not in (None, "user", "chat", "voice"):
            continue                                   # only what the user asked for, not background work
        if not any(st.get("tool") for st in d.get("steps", [])) and r["status"] not in ("failed", "unverified"):
            continue                                   # conversation ('hello, how are you') isn't a skill topic
        text = f"{r['title']} {d.get('objective', '')[:300]}"
        for t in _terms(text):
            count[t] += 1
            where[t].add(idx)
            if r["status"] in ("failed", "unverified"):
                failed[t] += 1
            if len(examples[t]) < 3 and r["title"] not in examples[t]:
                examples[t].append(r["title"][:70])
    need = int(cfg.get("skill_min_mentions", 3))
    lib = SkillLibrary(s.store)
    sessions = " ".join(x["objective"].lower() for x in lib.sessions(200))
    picks: list[dict] = []
    covered: list[set[int]] = []
    # most mentioned (failures count double) first; on a tie the longer phrase ('excel formulas' before 'excel')
    for term, n in sorted(count.items(), key=lambda kv: (-(kv[1] + 2 * failed[kv[0]]), -len(kv[0]))):
        if n < need:
            continue
        mine = where[term]
        if any(len(mine & other) >= 0.6 * min(len(mine), len(other)) for other in [p["tasks"] for p in picks]
               + covered):
            continue        # mostly the same requests as a better-named pick, or as a topic a skill already covers
        if lib.search(term, 1, usable_only=False) or term in sessions:
            covered.append(mine)
            continue
        picks.append({"term": term, "mentions": n, "failed": failed[term], "examples": examples[term],
                      "tasks": mine})
        if len(picks) >= int(cfg.get("max_skill_suggestions", 3)):
            break
    return picks


def skills(s: "Services", now: float, cfg: dict) -> list[dict]:
    out = []
    if not _table(s, "skills"):
        return out
    for r in s.store.query("SELECT id, name, needs_review FROM skills WHERE needs_review!='' AND enabled=1"):
        out.append(insight("skills", f"review:{r['id']}", "attention", f"Skill '{r['name']}' needs a re-check",
                           "Its sources changed or it failed recently; re-running its tests shows whether it still works.",
                           r["needs_review"][:300],
                           {"kind": "reverify", "arg": r["name"], "label": "Re-verify"}))
    for p in skill_recommendations(s, now, cfg):
        why = f"came up in {p['mentions']} of your requests in the last {cfg.get('skill_window_days', 30)} days"
        if p["failed"]:
            why += f", {p['failed']} of which failed or couldn't be verified"
        out.append(insight("skills", f"learn:{p['term']}", "info", f"Suggested skill to learn: {p['term']}",
                           "No skill in the library covers this yet. Learning it builds and tests a reusable skill "
                           "in the sandbox; you approve it before it's used.",
                           why + ". For example: " + "; ".join(p["examples"]),
                           {"kind": "learn", "arg": p["term"], "label": "Learn it"}))
    return out


# -- memory ----------------------------------------------------------------------------------------------------------
def memory(s: "Services", now: float, cfg: dict) -> list[dict]:
    pending = s.store.list_memories(approved=False)
    if not pending:
        return []
    oldest = min(m["created"] for m in pending)
    return [insight("memory", "pending", "attention" if now - oldest > 3 * DAY else "info",
                    f"{len(pending)} memory suggestion(s) await your review",
                    "Approve, edit or delete them on the Memory page; unapproved memories aren't used.",
                    f"Oldest from {_date(oldest)}.", {"kind": "open", "arg": "Memory", "label": "Open Memory"})]


# -- business ---------------------------------------------------------------------------------------------------------
def business(s: "Services", now: float, cfg: dict) -> list[dict]:
    if not _table(s, "biz_businesses") or not s.store.query("SELECT 1 FROM biz_businesses LIMIT 1"):
        return []
    out = []
    for b in s.store.query("SELECT * FROM biz_businesses ORDER BY created"):
        low = s.store.query("SELECT name, stock, reorder_level FROM biz_products WHERE business_id=? AND active=1 AND "
                            "track_stock=1 AND stock<=reorder_level ORDER BY name", (b["id"],))
        if low:
            out.append(insight("business", f"lowstock:{b['id']}:" + ",".join(p["name"] for p in low), "attention",
                               f"{b['name']}: {len(low)} product(s) at or below their reorder level",
                               "Reorder or adjust the reorder level on the Business page.",
                               ", ".join(f"{p['name']} ({p['stock']:g} left, reorder at {p['reorder_level']:g})"
                                         for p in low[:8])))
        pend = s.store.query("SELECT COUNT(*) AS n, MIN(created) AS first FROM biz_transactions WHERE business_id=? "
                             "AND status='pending'", (b["id"],))[0]
        if pend["n"]:
            out.append(insight("business", f"pending:{b['id']}", "attention",
                               f"{b['name']}: {pend['n']} proposed transaction(s) waiting for your approval",
                               "They aren't counted in any figure until you approve them.",
                               f"Oldest proposed {_date(pend['first'])}.",
                               {"kind": "open", "arg": "Business", "label": "Open Business"}))
        last = s.store.query("SELECT MAX(date) AS d, COUNT(*) AS n FROM biz_transactions WHERE business_id=? AND "
                             "status='confirmed'", (b["id"],))[0]
        if last["n"]:
            idle = (dt.date.fromtimestamp(now) - dt.date.fromisoformat(last["d"])).days
            if idle >= int(cfg.get("ledger_stale_days", 14)):
                out.append(insight("business", f"stale:{b['id']}", "info",
                                   f"{b['name']}: no transactions recorded since {last['d']}",
                                   "Reports only know what's recorded. Import a recent bank or shop export if "
                                   "there was activity.", f"{last['n']} confirmed transaction(s) in total."))
    return out


# -- trading lab ------------------------------------------------------------------------------------------------------
def _trading_db(s: "Services") -> Path | None:
    path = str(getattr(s.store, "path", ":memory:"))
    if path == ":memory:":
        return None
    p = Path(path).with_name("trading.db")
    return p if p.exists() else None


def trading(s: "Services", now: float, cfg: dict) -> list[dict]:
    lab = s.extras.get("trading_lab")
    if lab is None:
        if _trading_db(s) is None:
            return []
        from jarvis.trading.lab import get_lab

        lab = get_lab(s)
    br = lab.broker
    out = []
    why = br.halted()
    if why:
        out.append(insight("trading", "halted", "warning", f"Paper trading is halted: {why}",
                           "No paper orders are placed and bots are paused until you say 'resume trading'.",
                           "Kill switch active."))
    for a in br.accounts():
        if a["halted"]:
            out.append(insight("trading", f"acct:{a['id']}", "warning", f"Paper account {a['name']} is halted",
                               "A risk limit stopped it. Review the journal, then resume it on the Trading page.",
                               a.get("halt_reason") or ""))
    for b in br.bots():
        st = (b.get("status") or "").lower()
        if not b["enabled"] and "proposed" in st:
            out.append(insight("trading", f"bot:{b['id']}", "info",
                               f"Paper bot {b['strategy']} on {b['symbol']} was proposed and is waiting for you",
                               "Agent-proposed bots start stopped. Start or delete it on the Trading page.",
                               b.get("status") or ""))
        elif not b["enabled"] and ("unreliable" in st or "paused" in st):
            out.append(insight("trading", f"bot:{b['id']}", "attention",
                               f"Paper bot {b['strategy']} on {b['symbol']} paused itself",
                               "It stopped because of a data or risk problem; check the journal before restarting it.",
                               b.get("status") or ""))
    return out


DETECTORS: dict[str, Callable[["Services", float, dict], list[dict]]] = {
    "projects": projects, "todos": todos, "workflows": workflows, "operations": operations,
    "improvements": improvements, "skills": skills, "memory": memory, "business": business, "trading": trading,
}


def run_all(s: "Services", now: float, cfg: dict, only: set[str] | None = None) -> tuple[list[dict], dict[str, Any]]:
    found, errors = [], {}
    for name, fn in DETECTORS.items():
        if only and name not in only:
            continue
        try:
            found.extend(fn(s, now, cfg))
        except Exception as e:  # noqa: BLE001  (one broken source must not hide the others)
            errors[name] = f"{type(e).__name__}: {e}"
    return found, errors
