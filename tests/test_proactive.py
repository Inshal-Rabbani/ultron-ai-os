"""V2.10 proactive intelligence: detectors, insight lifecycle, notification preferences, user-only actions,
briefing, commands, tools and scheduling. All offline."""
import datetime as dt
import json
import time

import pytest

from jarvis.automation.task_engine import Task
from jarvis.core import events
from jarvis.core.tools import execute_tool
from jarvis.proactive import detectors
from jarvis.proactive.engine import get_proactive, in_quiet_hours
from jarvis.proactive.insights import insight

DAY = 86400
NOON = dt.datetime.combine(dt.date.today(), dt.time(12, 0)).timestamp()


@pytest.fixture
def eng(jarvis):
    jarvis.settings.set("proactive.quiet_hours", "", persist=False)
    e = get_proactive(jarvis.services)
    jarvis.replies = []
    jarvis.orchestrator.reply = lambda text, agent="jarvis", speak=True: jarvis.replies.append(
        {"text": text, "agent": agent, "speak": speak})
    return e


def open_titles(e, category=None):
    return [i["title"] for i in e.insights.list("open", category)]


def add_task(s, title, status="completed", source="chat", steps=None, age=0.0):
    t = Task(title, title, "computer", source=source)
    t.status = status
    d = t.to_dict()
    d["steps"] = steps or []
    s.store.save_task(t.id, title, status, d)
    if age:
        s.store.execute("UPDATE tasks SET updated=? WHERE id=?", (time.time() - age, t.id))
    return t.id


# -- detectors ---------------------------------------------------------------------------------------------------

def test_stalled_projects_and_progress(jarvis, eng):
    s = jarvis.services
    now = time.time()
    s.store.upsert_project("Website redesign", "portfolio")
    s.store.upsert_project("Tax filing")
    s.store.upsert_project("Old idea", status="done")
    s.store.add_todo("Pick fonts", "Website redesign")
    tid = s.store.add_todo("File return", "Tax filing", now - DAY)
    s.store.execute("UPDATE projects SET updated=?", (now - 20 * DAY,))
    s.store.execute("UPDATE todos SET created=?", (now - 20 * DAY,))
    s.store.execute("UPDATE projects SET updated=? WHERE name='Tax filing'", (now - 2 * DAY,))
    eng.scan(notify=False)
    assert open_titles(eng, "projects") == ["Project 'Website redesign' has had no activity for 20 days"]
    i = eng.insights.list("open", "projects")[0]
    assert "Open to-dos: 1" in i["evidence"] and i["action"]["kind"] == "next_step"
    s.store.add_project_note("Website redesign", "sent drafts to Asha")         # activity: resolves itself
    assert eng.scan(notify=False)["resolved"] >= 1 and not open_titles(eng, "projects")
    text = detectors.progress_text(detectors.project_progress(s))
    assert "Tax filing: 0/1 to-dos done, 1 overdue" in text and "Old idea" not in text
    s.store.complete_todo(tid)
    assert "Tax filing: 1/1 to-dos done, 1 done this week" in detectors.progress_text(detectors.project_progress(s))


def test_overdue_and_due_today_todos(jarvis, eng):
    s = jarvis.services
    s.store.add_todo("Call bank", due=time.time() - 3600)
    s.store.add_todo("Water plants", due=dt.datetime.combine(dt.date.today(), dt.time(23, 50)).timestamp())
    s.store.add_todo("Someday")
    eng.scan(notify=False)
    titles = open_titles(eng, "todos")
    assert "1 overdue to-do(s)" in titles and "1 to-do(s) due today" in titles


def test_failing_scheduled_jobs_and_watchers(jarvis, eng):
    s = jarvis.services
    state = {"fail": True}

    def job(payload):
        if state["fail"]:
            raise RuntimeError("printer offline")

    s.scheduler.register_action("print_report", job)
    sid = s.scheduler.every(60, "print_report", {"text": "weekly report"})
    for _ in range(2):
        s.store.execute("UPDATE schedules SET next_run=? WHERE id=?", (time.time() - 1, sid))
        s.scheduler.run_due()
    s.store.execute("INSERT INTO watchers(id, kind, target, label, params, state, created) VALUES "
                    "('w1','folder','D:/gone','Downloads','{}',?,?)", (json.dumps({"error": "folder missing"}),
                                                                       time.time()))
    eng.scan(notify=False)
    ins = {i["title"]: i for i in eng.insights.list("open", "workflows")}
    job_i = ins["Scheduled job 'weekly report' failed 2 time(s) in a row"]
    assert job_i["level"] == "warning" and "printer offline" in job_i["evidence"]
    assert "Watcher 'Downloads' can't check its target" in ins
    state["fail"] = False
    s.store.execute("UPDATE schedules SET next_run=? WHERE id=?", (time.time() - 1, sid))
    s.scheduler.run_due()                                         # success resets the failure count
    eng.scan(notify=False)
    assert not any("weekly report" in t for t in open_titles(eng, "workflows"))


def test_operations_failed_tasks_tools_and_self_check(jarvis, eng):
    from jarvis.selfimprove.engine import SCHEMA

    s = jarvis.services
    fail = [{"description": "x", "tool": "open_application", "status": "failed", "output": "app not found: Photoshop"}]
    for k in range(3):
        add_task(s, f"edit photo {k}", "failed", steps=fail)
    add_task(s, "old failure", "failed", age=3 * DAY)
    with s.store._lock:
        s.store.conn.executescript(SCHEMA)
    s.store.execute("CREATE TABLE IF NOT EXISTS health_reports (id TEXT PRIMARY KEY, mode TEXT NOT NULL, summary TEXT "
                    "NOT NULL, issues TEXT NOT NULL, metrics TEXT NOT NULL, created REAL NOT NULL)")
    issues = [{"id": "abc12345", "kind": "error", "severity": "high", "title": "KeyError in app.py", "detail": "tb",
               "file": "jarvis/x.py", "line": 3, "fixable": True, "suggestion": "guard the key"},
              {"id": "def67890", "kind": "quality", "severity": "medium", "title": "Unused import", "detail": "",
               "file": "jarvis/y.py", "line": 1, "fixable": True, "suggestion": ""}]
    s.store.execute("INSERT INTO health_reports VALUES ('r1','quick','2 issues',?, '{}', ?)",
                    (json.dumps(issues), time.time() - 10 * DAY))
    s.store.execute("INSERT INTO improvements(id, title, status, branch, created, updated) VALUES "
                    "('p1','Fix the index sync','ready','improve/p1',?,?)", (time.time(), time.time()))
    eng.scan(notify=False)
    ops = {i["title"]: i for i in eng.insights.list("open", "operations")}
    assert "3 task(s) failed or couldn't be verified in the last 24 hours" in ops       # the old one isn't counted
    assert "Photoshop" in ops["The open_application tool failed 3 times this week"]["evidence"]
    hi = ops["Self check: KeyError in app.py"]
    assert hi["level"] == "warning" and hi["action"] == {"kind": "propose_fix", "arg": "abc12345",
                                                         "label": "Propose a fix"}
    assert ops["Last self check was 10 days ago"]["action"]["kind"] == "self_check"
    imp = open_titles(eng, "improvements")
    assert "Improvement ready for your review: Fix the index sync" in imp and "Could be fixed: Unused import" in imp
    s.store.execute("UPDATE improvements SET issue=? WHERE id='p1'", (json.dumps({"id": "abc12345"}),))
    eng.scan(notify=False)                                  # a fix already exists: point to it, don't propose another
    hi = {i["title"]: i for i in eng.insights.list("open", "operations")}["Self check: KeyError in app.py"]
    assert hi["action"]["kind"] == "open" and "ready for your review: improvement p1" in hi["detail"]


def test_skill_recommendations(jarvis, eng):
    from jarvis.learning.library import SkillLibrary

    s = jarvis.services
    used = [{"description": "x", "tool": "read_text_file", "status": "done"}]
    for k in range(3):
        add_task(s, f"convert the pdf invoices to excel ({k})", "failed" if k == 0 else "completed", steps=used)
    for k in range(4):
        add_task(s, f"resize photos for instagram {k}", source="schedule", steps=used)   # background work: ignored
    for k in range(5):
        add_task(s, f"hello jarvis, how is it going {k}")                               # conversation: ignored
    add_task(s, "convert pdf invoices again", age=40 * DAY, steps=used)                 # outside the window
    picks = detectors.skill_recommendations(s, cfg={"skill_min_mentions": 3})
    assert [p["term"] for p in picks] == ["pdf invoices"]                           # one suggestion per topic
    assert picks[0]["mentions"] == 3 and picks[0]["failed"] == 1
    eng.scan(notify=False)
    i = eng.insights.list("open", "skills")[0]
    assert i["action"] == {"kind": "learn", "arg": "pdf invoices", "label": "Learn it"} and i["level"] == "info"
    SkillLibrary(s.store).save("pdf invoices to excel", "extract invoice tables")    # now covered by a skill
    assert detectors.skill_recommendations(s, cfg={"skill_min_mentions": 3}) == []
    sid = SkillLibrary(s.store).get("pdf invoices to excel")["id"]
    SkillLibrary(s.store).mark_review(sid, "source page changed")
    eng.scan(notify=False)
    titles = open_titles(eng, "skills")
    assert len(titles) == 1 and titles[0].endswith("needs a re-check") and "pdf" in titles[0]
    assert eng.insights.list("open", "skills")[0]["action"]["kind"] == "reverify"


def test_memory_business_and_trading_sources(jarvis, eng):
    from jarvis.business.service import get_business
    from tests.test_trading import FakeExchange

    s = jarvis.services
    s.store.add_memory("likes dark mode", source="agent")
    svc = get_business(s)
    svc.ledger.add_product("Mug", unit_cost="100", price="300", stock=2, reorder_level=5)
    svc.record("income", "900", "2026-01-05", description="old sale", actor="user")
    svc.record("expense", "50", description="agent idea", actor="agent")
    from jarvis.trading.lab import TradingLab

    ex = FakeExchange()
    lab = TradingLab(s, ":memory:", http_get=ex,
                     price_fn=lambda sym: {"price": ex.bars[sym][-1]["close"], "time": time.time(), "source": "f"})
    s.extras["trading_lab"] = lab
    try:
        lab.broker.add_bot(lab.broker.account()["id"], "BTCUSDT", "sma_cross", None, "1d", 0.2, source="agent")
        lab.broker.halt_all("testing", source="agent")
        eng.scan(notify=False)
        assert open_titles(eng, "memory") == ["1 memory suggestion(s) await your review"]
        biz = open_titles(eng, "business")
        assert any("1 product(s) at or below their reorder level" in t for t in biz)
        assert any("1 proposed transaction(s) waiting" in t for t in biz)
        assert any("no transactions recorded since 2026-01-05" in t for t in biz)
        tr = open_titles(eng, "trading")
        assert "Paper trading is halted: testing" in tr and any("was proposed and is waiting" in t for t in tr)
        brief = eng.briefing(rescan=False)
        assert "Business (from your confirmed records)" in brief and "Paper trading (simulated)" not in brief
    finally:
        lab.close()


# -- lifecycle and preferences -------------------------------------------------------------------------------------

def test_insight_lifecycle_dismiss_snooze_reopen(jarvis, eng):
    st = eng.insights
    a = insight("todos", "a", "attention", "A")
    b = insight("todos", "b", "info", "B")
    assert st.sync([a, b], covered={"todos"})["new"] == 2
    ia = st.get(st.list("open")[0]["id"])
    eng.dismiss(ia["id"], "chat")
    st.sync([a, b], covered={"todos"})
    assert st.get(ia["id"])["status"] == "dismissed"                       # stays dismissed while it persists
    st.sync([b], covered={"todos"})
    assert st.get(ia["id"])["status"] == "resolved"
    st.sync([a, b], covered={"todos"})
    assert st.get(ia["id"])["status"] == "open"                            # came back: reopened as new
    now = time.time()
    eng.snooze(ia["id"], 2, "chat", now=now)
    st.sync([a, b], now + DAY, covered={"todos"})
    assert st.get(ia["id"])["status"] == "snoozed"
    st.sync([a, b], now + 3 * DAY, covered={"todos"})
    assert st.get(ia["id"])["status"] == "open"
    st.sync([], covered={"projects"})                                      # other categories don't resolve these
    assert len(st.list("open")) == 2
    with pytest.raises(ValueError):
        eng.snooze(ia["id"], 500, "chat")


def test_notification_policy(jarvis, eng):
    s = jarvis.services
    seen = []
    s.bus.subscribe(events.NOTIFICATION, lambda ev: seen.append(ev.data))
    st = eng.insights
    st.sync([insight("todos", "x", "attention", "Overdue thing"), insight("skills", "y", "info", "Idea")])
    assert eng.notify_due(NOON) == [st.list("open", "todos")[0]["id"]]     # info is below the default level
    assert seen[-1]["title"] == "JARVIS: for your attention" and jarvis.replies[-1]["speak"] is False
    assert eng.notify_due(NOON + 60) == []                                  # already told
    st.sync([insight("todos", "x", "warning", "Overdue thing"), insight("skills", "y", "info", "Idea")])
    assert len(eng.notify_due(NOON + 120)) == 1                             # escalated: told again
    assert eng.notify_due(NOON + 4 * DAY) and eng.notify_due(NOON + 4 * DAY + 60) == []   # reminder after 3 days
    jarvis.settings.set("proactive.quiet_hours", "11:00-13:00", persist=False)
    st.sync([insight("todos", "z", "attention", "New thing")])
    assert eng.notify_due(NOON + 4 * DAY + 120) == [] and "quiet hours" in eng.why_quiet(NOON)
    jarvis.settings.set("proactive.quiet_hours", "", persist=False)
    jarvis.settings.set("proactive.max_per_day", 0, persist=False)
    assert eng.notify_due(NOON + 4 * DAY + 180) == [] and "limit" in eng.why_quiet()
    jarvis.settings.set("proactive.max_per_day", 4, persist=False)
    jarvis.settings.set("proactive.categories.todos", False, persist=False)
    assert eng.notify_due(NOON + 4 * DAY + 240) == []                       # category switched off
    jarvis.settings.set("proactive.categories.todos", True, persist=False)
    s.security.emergency_stop("test")
    assert eng.notify_due(NOON + 4 * DAY + 300) == [] and eng.why_quiet() == "emergency stop is active"
    s.security.reset_stop()
    jarvis.settings.set("proactive.speak", True, persist=False)
    st.sync([insight("todos", "q", "attention", "One more")])
    assert eng.notify_due(NOON + 4 * DAY + 360) and jarvis.replies[-1]["speak"] is True
    jarvis.settings.set("proactive.notify", False, persist=False)
    st.sync([insight("todos", "r", "warning", "Last")])
    assert eng.notify_due(NOON + 4 * DAY + 420) == []


def test_one_notification_combines_everything_due(jarvis, eng):
    eng.insights.sync([insight("todos", str(k), "attention", f"Thing {k}") for k in range(8)])
    ids = eng.notify_due(NOON)
    assert len(ids) == 8 and len(eng.insights.recent_log("notify")) == 1
    assert jarvis.replies[-1]["text"].startswith("8 things for your attention") and "…and 2 more" in \
        jarvis.replies[-1]["text"]


def test_quiet_hours_parsing():
    t = lambda h, m=0: dt.datetime.combine(dt.date.today(), dt.time(h, m)).timestamp()  # noqa: E731
    assert in_quiet_hours("22:00-07:00", t(23)) and in_quiet_hours("22:00-07:00", t(6, 59))
    assert not in_quiet_hours("22:00-07:00", t(7)) and not in_quiet_hours("22:00-07:00", t(12))
    assert in_quiet_hours("13:00-14:00", t(13, 30)) and not in_quiet_hours("", t(1))
    assert not in_quiet_hours("25:00-07:00", t(1))


def test_disabled_category_is_not_scanned(jarvis, eng):
    jarvis.services.store.add_todo("Late", due=time.time() - 3600)
    eng.scan(notify=False)
    assert open_titles(eng, "todos")
    jarvis.settings.set("proactive.categories.todos", False, persist=False)
    eng.scan(notify=False)
    assert not open_titles(eng, "todos")


def test_a_broken_detector_doesnt_stop_the_scan(jarvis, eng, monkeypatch):
    jarvis.services.store.add_todo("Late", due=time.time() - 3600)
    eng.scan(notify=False)
    monkeypatch.setitem(detectors.DETECTORS, "todos", lambda *a: 1 / 0)
    jarvis.services.store.add_memory("likes tea", source="agent")
    r = eng.scan(notify=False)
    assert "ZeroDivisionError" in r["errors"]["todos"]
    assert open_titles(eng, "todos") and open_titles(eng, "memory")      # its old insights aren't resolved


# -- actions are the user's -----------------------------------------------------------------------------------------

def test_accept_is_user_only_and_goes_through_the_command_path(jarvis, eng, monkeypatch):
    calls = []
    monkeypatch.setattr(jarvis.orchestrator, "handle", lambda text, source="chat": calls.append((text, source)))
    eng.insights.sync([insight("skills", "l", "info", "Learn", action={"kind": "learn", "arg": "pdf; rm -rf /*",
                                                                          "label": "Learn it"}),
                       insight("memory", "m", "info", "Mem", action={"kind": "open", "arg": "Memory", "label": "Open"}),
                       insight("todos", "n", "info", "No action")])
    ids = {i["title"]: i["id"] for i in eng.insights.list("open")}
    for verb in (eng.accept, eng.dismiss):
        with pytest.raises(PermissionError):
            verb(ids["Learn"], "agent")
    with pytest.raises(PermissionError):
        eng.snooze(ids["Learn"], 3, "schedule")
    msg, task = eng.accept(ids["Learn"], "ui")
    assert calls == [("learn pdf rm -rf", "chat")]                         # cleaned to plain words
    assert eng.insights.get(ids["Learn"])["status"] == "done"
    assert eng.accept(ids["Mem"], "chat")[0] == "Open the Memory page to deal with it." and len(calls) == 1
    with pytest.raises(ValueError, match="no suggested action"):
        eng.accept(ids["No action"], "chat")
    with pytest.raises(ValueError, match="is done"):
        eng.accept(ids["Learn"], "chat")
    refused = jarvis.store.query("SELECT * FROM audit_log WHERE action LIKE 'proactive.%' AND decision='refused'")
    assert len(refused) == 3


def test_commands(jarvis, eng):
    orch = jarvis.orchestrator
    s = jarvis.services
    s.store.add_todo("Call bank", due=time.time() - 3600)
    s.store.upsert_project("Garden")
    assert orch._proactive_command("what needs my attention?", "chat") is None
    assert "1 overdue to-do(s)" in jarvis.replies[-1]["text"]
    iid = eng.insights.list("open", "todos")[0]["id"]
    assert orch._proactive_command("how are my projects going", "voice") is None
    assert "Garden: no to-dos" in jarvis.replies[-1]["text"]
    assert orch._proactive_command("recommend skills", "chat") is None and "Nothing keeps coming up" in \
        jarvis.replies[-1]["text"]
    assert orch._proactive_command(f"dismiss insight {iid}", "agent") is None
    assert "Only you" in jarvis.replies[-1]["text"] and eng.insights.get(iid)["status"] == "open"
    assert orch._proactive_command(f"snooze insight {iid} for 1 week", "chat") is None
    assert "7 day(s)" in jarvis.replies[-1]["text"] and eng.insights.get(iid)["status"] == "snoozed"
    assert orch._proactive_command("turn off notifications", "schedule") is None
    assert jarvis.settings.get("proactive.notify") is True
    assert orch._proactive_command("turn off notifications", "chat") is None
    assert jarvis.settings.get("proactive.notify") is False
    assert orch._proactive_command("quiet hours 23:00 to 06:30", "voice") is None
    assert jarvis.settings.get("proactive.quiet_hours") == "23:00-06:30"
    assert orch._proactive_command("quiet hours 25:00 to 06:30", "chat") is None and "Use times" in \
        jarvis.replies[-1]["text"]
    assert orch._proactive_command("accept insight ffffff", "chat") is None and "no insight" in \
        jarvis.replies[-1]["text"]
    for text in ("open notepad", "what is the time", "show my paper account", "learn excel"):
        assert orch._proactive_command(text, "chat") is False, text


def test_tools_are_read_only(jarvis, eng):
    from jarvis.agents.registry import AGENTS, PROACTIVE

    s = jarvis.services
    names = set(s.tools.names())
    assert set(PROACTIVE) <= names and set(PROACTIVE) <= set(AGENTS["assistant"].tools)
    assert not [n for n in names if any(w in n for w in ("accept_insight", "dismiss", "snooze"))]
    s.store.add_todo("Late", due=time.time() - 3600)
    r = execute_tool(s, "list_insights", {"rescan": True}, "assistant")
    assert r.ok and "overdue to-do" in r.output and "the user says 'accept insight" not in r.output
    assert execute_tool(s, "project_progress", {}, "assistant").ok
    assert "No recurring topic" in execute_tool(s, "skill_recommendations", {}, "assistant").output
    for n in PROACTIVE:
        assert s.tools.get(n).risk.value == "read"


def test_briefing_sections(jarvis, eng):
    s = jarvis.services
    s.store.add_todo("Call bank", due=time.time() - 3600)
    s.store.upsert_project("Garden")
    s.scheduler.at(dt.datetime.combine(dt.date.today(), dt.time(23, 55)).timestamp(), "reminder", {"text": "pills"})
    r = execute_tool(s, "daily_briefing", {}, "assistant")
    assert r.ok
    text = r.output
    for part in ("Today", "OVERDUE Call bank", "23:55 reminder: pills", "Needs your attention", "1 overdue to-do(s)",
                 "Projects", "Garden"):
        assert part in text, part
    assert eng.insights.recent_log("briefing")


def test_app_schedules_one_scan_job(jarvis):
    jarvis.schedule_proactive_scan()
    jarvis.schedule_proactive_scan()
    jobs = [r for r in jarvis.services.scheduler.list() if r["action"] == "proactive_scan"]
    assert len(jobs) == 1 and jobs[0]["spec"] == "3600"
    jarvis.settings.set("proactive.scan_minutes", 30, persist=False)
    jarvis.schedule_proactive_scan()
    jobs = [r for r in jarvis.services.scheduler.list() if r["action"] == "proactive_scan"]
    assert len(jobs) == 1 and jobs[0]["spec"] == "1800"
    jarvis.settings.set("proactive.enabled", False, persist=False)
    jarvis.schedule_proactive_scan()
    assert not [r for r in jarvis.services.scheduler.list() if r["action"] == "proactive_scan"]


def test_first_scan_runs_soon_after_start_and_respects_the_emergency_stop(jarvis, eng):
    jarvis.services.store.add_todo("Late", due=time.time() - 3600)
    jarvis.services.security.emergency_stop("test")
    jarvis._first_proactive_scan(delay=0.01)
    jarvis._proactive_timer.join(5)
    assert not open_titles(eng, "todos")
    jarvis.services.security.reset_stop()
    jarvis._first_proactive_scan(delay=0.01)
    jarvis._proactive_timer.join(5)
    assert open_titles(eng, "todos") == ["1 overdue to-do(s)"]
    assert jarvis.replies and "overdue" in jarvis.replies[-1]["text"]       # notified per the preferences
