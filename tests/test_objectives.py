"""V2.13 objectives: lifecycle, parallel steps, evidence-based checks, repair, review, persistence, user-only control.
A scripted fake model stands in for the AI; the agents' tool calls are real (read-only listing of the workspace)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from jarvis.integrations.llm.base import ToolCall, TurnResult
from jarvis.objectives import model as M
from jarvis.objectives.engine import ObjectiveEngine, get_objectives

PLAN = {"items": [
    {"id": 1, "title": "Collect requirements", "agent": "research", "instructions": "List the workspace.",
     "tools": ["list_directory", "launch_rockets"], "depends_on": [], "check": "workspace listing shown"},
    {"id": 2, "title": "Write the flaky script", "agent": "engineer", "instructions": "List the workspace too.",
     "tools": ["list_directory", "run_python"], "depends_on": [], "check": "listing shown"},
    {"id": 3, "title": "Summarise", "agent": "assistant", "instructions": "Summarise steps 1 and 2.",
     "tools": [], "depends_on": [1, 2, 7], "check": "summary written"},
]}


class FakeSession:
    def __init__(self, provider, system, tools):
        self.p, self.tools = provider, {t["name"] for t in tools}

    def send(self, text, image_png=None):
        self.p.agent_prompts.append(text)
        time.sleep(self.p.agent_delay)
        if "list_directory" in self.tools:
            return TurnResult("", [ToolCall("c1", "list_directory", {"path": "~"})])
        return TurnResult("Summary: both steps are done.")

    def submit_tool_outputs(self, outputs):
        return TurnResult("Done: I listed the workspace and checked the output.")


class FakeModel:
    """Answers the objective engine's JSON prompts by their role; agents get a session that lists the workspace."""
    name = "fake"

    def __init__(self, understanding=None, plan=None, verdict=None, criteria_met=True, agent_delay=0.3):
        self.understanding = understanding or {
            "summary": "A tested script and a summary.", "deliverables": ["script"], "criteria": ["Script works",
            "Summary written"], "constraints": [], "assumptions": ["Use Python"], "questions": [], "research": []}
        self.plan = plan or PLAN
        self.verdict = verdict or (lambda title, n: (True, f"tool output for '{title}' shows it"))
        self.criteria_met = criteria_met
        self.agent_delay = agent_delay
        self.calls: dict[str, int] = {}
        self.reviews: dict[str, int] = {}
        self.prompts: list[tuple[str, str]] = []
        self.agent_prompts: list[str] = []

    def _count(self, k):
        self.calls[k] = self.calls.get(k, 0) + 1

    def complete_json(self, system, prompt, complexity="simple"):
        self.prompts.append((system, prompt))
        if "precise brief" in system:
            self._count("understand")
            return json.dumps(self.understanding)
        if "plan work" in system:
            self._count("plan")
            return "Here is the plan: " + json.dumps(self.plan)
        if "reviewer of an AI agent" in system:
            self._count("review")
            title = prompt.split("Work item: ", 1)[1].split("\n", 1)[0]
            self.reviews[title] = self.reviews.get(title, 0) + 1
            ok, why = self.verdict(title, self.reviews[title])
            return json.dumps({"passed": ok, "reason": why, "fix": "" if ok else "do it properly"})
        if "strict reviewer" in system:
            self._count("criteria")
            crit = prompt.split("Acceptance criteria:\n", 1)[1].split("\n\n", 1)[0].splitlines()
            return json.dumps({"criteria": [{"criterion": c[2:], "met": self.criteria_met, "evidence": "step 2 output"}
                                            for c in crit], "summary": "All done and checked.", "next_steps": []})
        raise AssertionError(system)

    def complete(self, system, prompt, complexity="simple"):
        return self.complete_json(system, prompt, complexity)

    def session(self, system, tools, complexity="complex", history=None):
        return FakeSession(self, system, tools)

    def available(self):
        return True, "fake"


def use(jarvis, model):
    class R:
        def active_provider(self):
            return model

        def refresh(self):
            return {}

        def describe(self):
            return "fake"

        def fallbacks(self, current=None):
            return []

    jarvis.services.router = R()
    return model


def wait_for(eng, oid, statuses, timeout=30.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        o = eng.get(oid)
        if o and o["status"] in statuses:
            return o
        time.sleep(0.05)
    raise AssertionError(f"objective {oid} still {eng.get(oid)['status']} ({eng.get(oid)['phase']})")


def test_objective_runs_in_parallel_checks_evidence_repairs_and_reports(jarvis):
    flaky = lambda title, n: (n > 1 or "flaky" not in title, "second try shows it" if n > 1 else "no evidence yet")  # noqa: E731
    model = use(jarvis, FakeModel(verdict=flaky))
    s = jarvis.services
    eng = get_objectives(s)
    obj = eng.start("Build a tested script and summarise the work")
    o = wait_for(eng, obj["id"], M.FINAL)
    assert o["status"] == M.COMPLETED, (o["status"], o["error"], [(i["id"], i["status"]) for i in o["items"]])
    i1, i2, i3 = o["items"]
    assert [i["status"] for i in o["items"]] == [M.PASSED] * 3
    assert i1["tools"] == ["list_directory"]                       # unknown tools are dropped
    assert "run_python" in i2["needs_approval"]                     # execute risk asks the user (default policy)
    assert i3["depends_on"] == [1, 2]                               # a reference to a step that doesn't exist is dropped
    assert i2["attempts"] == 2 and model.reviews["Write the flaky script"] == 2   # failed check -> repaired
    repair = [p for p in model.agent_prompts if "did not pass the check" in p]
    assert repair and "no evidence yet" in repair[0] and "do it properly" in repair[0]
    t1, t2 = (s.tasks.tasks[i1["task_ids"][0]], s.tasks.tasks[i2["task_ids"][0]])
    assert t2.created < t1.finished and t1.created < t2.finished    # independent steps ran at the same time
    t3 = s.tasks.tasks[i3["task_ids"][0]]
    assert t3.created >= max(t1.finished, s.tasks.tasks[i2["task_ids"][-1]].finished)   # dependent step waited
    dep_prompt = next(p for p in model.agent_prompts if "Summarise steps" in p)
    assert "[Result of step 1" in dep_prompt and "[Result of step 2" in dep_prompt
    assert all(r["met"] for r in o["criteria_results"])
    report = Path(o["report_path"]).read_text(encoding="utf-8")
    assert "completed (verified)" in report and "Script works" in report and "list_directory" not in report[:50]
    parent = s.tasks.tasks[o["task_id"]]
    t0 = time.time()
    while parent.status in ("queued", "planning", "running", "verifying") and time.time() - t0 < 10:
        time.sleep(0.05)        # the objective is saved a moment before its background task finishes verifying
    assert parent.status == "completed" and parent.plan[0].startswith("1. Collect")
    assert {"objective.start"} <= {r["action"] for r in s.store.query("SELECT action FROM audit_log")}


def test_blocking_questions_wait_for_the_user_and_answers_resume(jarvis):
    u = {"summary": "x", "criteria": ["done"], "questions": ["Which channel name?"], "research": []}
    model = use(jarvis, FakeModel(understanding=u, plan={"items": [PLAN["items"][2] | {"depends_on": []}]}))
    eng = get_objectives(jarvis.services)
    oid = eng.start("Build an automated YouTube content production workflow")["id"]
    o = wait_for(eng, oid, {M.WAITING})
    assert o["items"] == [] and "Which channel name?" in eng.text(o)
    assert any("Which channel name?" in m["content"] for m in jarvis.store.recent_messages(
        jarvis.orchestrator.conversation_id, 10))
    model.understanding = {**u, "questions": ["Still asking?"]}     # answered once: no second round of questions
    eng.resume(oid, "Yami Playz")
    o = wait_for(eng, oid, M.FINAL)
    assert o["status"] == M.COMPLETED and o["clarifications"] == ["Yami Playz"]
    assert "Yami Playz" in model.prompts[-4][1] or any("Yami Playz" in p for _, p in model.prompts if "brief" in _)
    assert any("Yami Playz" in p for p in model.agent_prompts)


def test_a_step_that_keeps_failing_skips_its_dependents_and_the_result_is_partial(jarvis):
    jarvis.settings.set("objectives.max_repairs", 1, persist=False)
    never = lambda title, n: ("flaky" not in title, "the output shows no script was written")  # noqa: E731
    use(jarvis, FakeModel(verdict=never))
    eng = get_objectives(jarvis.services)
    o = wait_for(eng, eng.start("Build a tested script and summarise the work")["id"], M.FINAL)
    st = {i["id"]: (i["status"], i["attempts"]) for i in o["items"]}
    assert st == {1: (M.PASSED, 1), 2: (M.ITEM_FAILED, 2), 3: (M.SKIPPED, 0)}
    assert o["status"] == M.PARTIAL
    report = Path(o["report_path"]).read_text(encoding="utf-8")
    assert "partly done" in report and "no script was written" in report
    assert jarvis.services.tasks.tasks[o["task_id"]].status == "unverified"   # not shown as a verified success


def test_criteria_must_be_supported_and_failed_tasks_need_no_review(jarvis):
    model = use(jarvis, FakeModel(criteria_met=False, plan={"items": [PLAN["items"][0]]}))
    eng = get_objectives(jarvis.services)
    o = wait_for(eng, eng.start("List the workspace and confirm it")["id"], M.FINAL)
    assert o["items"][0]["status"] == M.PASSED and o["status"] == M.PARTIAL   # a step passed, criteria not shown

    # a work item whose task fails is failed outright: the reviewer isn't asked to bless it
    eng2 = ObjectiveEngine(jarvis.services)
    obj = M.new_objective("x" * 10)
    it = M.new_item(1, "t", "research", "i", "c", [], [], [], [])
    from jarvis.automation.task_engine import Task

    task = Task("t")
    task.status, task.error = "failed", "tool crashed"
    before = model.calls.get("review", 0)
    eng2._check_item(type("H", (), {"check": lambda self: None, "step": lambda *a, **k: None})(), obj, it, task, model)
    assert it["verdict"] == "failed" and "tool crashed" in it["reason"] and model.calls.get("review", 0) == before


def test_restart_pauses_running_objectives_and_resume_keeps_passed_steps(jarvis):
    model = use(jarvis, FakeModel())
    s = jarvis.services
    eng = get_objectives(s)
    obj = M.new_objective("Build a tested script and summarise the work")
    obj["understanding"] = model.understanding | {"research": []}
    obj["research_notes"] = ""
    obj["items"] = [M.new_item(i["id"], i["title"], i["agent"], i["instructions"], i["check"],
                               [d for d in i["depends_on"] if d < i["id"]], [], [], []) for i in PLAN["items"]]
    obj["items"][0].update(status=M.PASSED, attempts=1, report="listed", task_ids=["old1"])
    obj["items"][1].update(status=M.ITEM_RUNNING, task_ids=["old2"])
    obj["status"] = M.RUNNING
    eng.db.save(obj)
    fresh = ObjectiveEngine(s)                                       # as at the next start-up
    o = fresh.get(obj["id"])
    assert o["status"] == M.PAUSED and o["items"][1]["status"] == M.PENDING and "closed" in o["log"][-1]["text"]
    s.extras["objectives"] = fresh
    fresh.resume(obj["id"])
    o = wait_for(fresh, obj["id"], M.FINAL)
    assert o["status"] == M.COMPLETED
    assert o["items"][0]["task_ids"] == ["old1"]                     # the passed step wasn't redone
    assert model.calls.get("understand", 0) == 0 and model.calls.get("plan", 0) == 0


def test_cancel_and_emergency_stop(jarvis):
    use(jarvis, FakeModel(agent_delay=1.5))
    s = jarvis.services
    eng = get_objectives(s)
    oid = eng.start("Build a tested script and summarise the work")["id"]
    t0 = time.time()
    while not any(i["task_ids"] for i in eng.get(oid)["items"]) and time.time() - t0 < 10:
        time.sleep(0.05)
    assert eng.cancel(oid)
    o = wait_for(eng, oid, {M.CANCELLED})
    kids = [s.tasks.tasks[t] for i in o["items"] for t in i["task_ids"]]
    t0 = time.time()
    while any(k.status not in ("cancelled", "completed", "unverified", "failed") for k in kids) and time.time() - t0 < 10:
        time.sleep(0.05)
    assert kids and all(k.status == "cancelled" for k in kids)

    oid2 = eng.start("Build another tested script and summarise it")["id"]
    t0 = time.time()
    while not any(i["task_ids"] for i in eng.get(oid2)["items"]) and time.time() - t0 < 10:
        time.sleep(0.05)
    s.security.emergency_stop("test")
    try:
        o = wait_for(eng, oid2, {M.PAUSED})
        assert "emergency stop" in o["log"][-1]["text"].lower()
    finally:
        s.security.reset_stop()


def test_without_a_model_the_objective_fails_plainly(jarvis):
    eng = get_objectives(jarvis.services)                            # the test router has no provider
    o = wait_for(eng, eng.start("Build a tested script and summarise the work")["id"], M.FINAL)
    assert o["status"] == M.FAILED and "No AI model" in o["error"]


def test_one_objective_at_a_time_the_next_waits(jarvis):
    use(jarvis, FakeModel(agent_delay=0.4, plan={"items": [PLAN["items"][0]]}))
    eng = get_objectives(jarvis.services)
    a = eng.start("First objective: list the workspace")["id"]
    b = eng.start("Second objective: list the workspace")["id"]
    assert eng.get(b)["status"] == M.QUEUED
    assert wait_for(eng, a, M.FINAL)["status"] == M.COMPLETED
    assert wait_for(eng, b, M.FINAL)["status"] == M.COMPLETED


def test_commands_and_read_only_agent_tools(jarvis):
    use(jarvis, FakeModel(plan={"items": [PLAN["items"][0]]}))
    orch, s = jarvis.orchestrator, jarvis.services
    orch.handle("objective: list my workspace and confirm what is there")
    eng = get_objectives(s)
    oid = eng.list()[0]["id"]
    wait_for(eng, oid, M.FINAL)
    orch.handle("objectives")
    orch.handle(f"objective {oid}")
    msgs = [m["content"] for m in s.store.recent_messages(orch.conversation_id, 40) if m["role"] == "assistant"]
    assert any(oid in m and "completed" in m for m in msgs)
    orch.handle("Jarvis, build an automated YouTube content production workflow")   # the spec's example
    assert len(eng.list()) == 2
    orch.handle(f"delete objective {oid}")
    assert eng.get(oid) is None
    names = [n for n in s.tools.names() if "objective" in n]
    assert sorted(names) == ["list_objectives", "objective_status"]           # agents can't start or cancel
    from jarvis.agents.registry import AGENTS

    assert "list_objectives" in AGENTS["orchestrator"].tools


# -- database safety (added after a damaged write-ahead journal stopped the installed app) -----------------------

def _damaged_db(tmp_path):
    import sqlite3
    import threading
    from types import SimpleNamespace

    p = tmp_path / "bad.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE t (x TEXT)")
    con.executemany("INSERT INTO t VALUES (?)", [("row %d " % i * 20,) for i in range(3000)])
    con.commit()
    con.close()
    raw = bytearray(p.read_bytes())
    raw[4096 * 3: 4096 * 5] = b"\xff" * 8192                      # overwrite two pages in the middle
    p.write_bytes(bytes(raw))
    return SimpleNamespace(path=str(p), conn=sqlite3.connect(p, check_same_thread=False), _lock=threading.RLock())


def test_quick_check_spots_damage_and_backups_refuse_it(tmp_path):
    from jarvis.memory import dbsafety

    bad = _damaged_db(tmp_path)
    assert dbsafety.quick_check(bad) != "ok"
    with pytest.raises(RuntimeError, match="damaged"):
        dbsafety.backup(bad, tmp_path / "b")
    assert not (tmp_path / "b").exists() or not list((tmp_path / "b").glob("*.db"))   # nothing written


def test_backups_are_consistent_and_rotated(jarvis, tmp_path, monkeypatch):
    import sqlite3

    from jarvis.memory import dbsafety

    jarvis.store.add_memory("likes tea", source="user", approved=True)
    folder = tmp_path / "backups"
    stamps = iter(f"20261206-0100{i:02d}" for i in range(10))
    monkeypatch.setattr(dbsafety.time, "strftime", lambda fmt, *a: next(stamps))
    made = [dbsafety.backup(jarvis.store, folder, keep=3) for _ in range(5)]
    files = sorted(folder.glob("jarvis-*.db"))
    assert [f.name for f in files] == [m.name for m in made[-3:]]           # only the newest 3 are kept
    con = sqlite3.connect(files[-1])
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT content FROM memories WHERE content='likes tea'").fetchone()
    con.close()


def test_start_up_stops_clearly_on_a_damaged_database(jarvis, monkeypatch):
    import sqlite3

    from jarvis.memory import dbsafety

    monkeypatch.setattr(dbsafety, "quick_check", lambda store: "database disk image is malformed")
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        jarvis.start()
    rows = jarvis.store.query("SELECT action FROM audit_log WHERE action='startup'")
    assert rows == []                                                # stopped before anything started


def test_overview_mentions_objectives_that_need_the_user(jarvis):
    from jarvis.core import overview

    eng = get_objectives(jarvis.services)
    obj = M.new_objective("Build an automated YouTube content production workflow")
    obj["status"] = M.WAITING
    eng.db.save(obj)
    sec = overview.snapshot(jarvis.services, time.time(), only=["tasks"])["sections"]["tasks"]
    assert any("1 waiting" in line for line in sec["lines"]) and sec["status"] == "attention"


def test_main_imports_and_explains_a_damaged_database(monkeypatch, tmp_path):
    """main.py isn't imported by the rest of the suite, so a syntax error there would only show at packaging time."""
    import importlib

    from PySide6.QtWidgets import QMessageBox

    import jarvis.core.config as cfg

    main = importlib.import_module("main")
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda parent, title, text: shown.append(text)))
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "data")
    main._database_damaged(RuntimeError("database disk image is malformed"))
    (tmp_path / "backups" / "db").mkdir(parents=True)
    (tmp_path / "backups" / "db" / "jarvis-20261206-010000.db").write_bytes(b"")
    main._database_damaged(RuntimeError("malformed"))
    assert "no automatic backup yet" in shown[0] and "malformed" in shown[0]
    assert "jarvis-20261206-010000.db" in shown[1] and "rename it jarvis.db" in shown[1]
