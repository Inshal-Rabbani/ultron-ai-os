"""Objective engine (V2.13, spec Module 4: autonomous execution).

An objective runs as one background task and moves through
    understand -> research (only if needed) -> plan -> build + test (+ diagnose and improve) -> review -> present.

* Work items go to specialist agents and run as their own tasks; items with no dependency between them run in
  parallel (``objectives.parallel``). Every tool call still goes through the normal permission gate.
* An item counts as done only when a reviewer, reading the tool calls and their outputs (not the agent's claims),
  says its check passed. A failed item is diagnosed and re-run up to ``objectives.max_repairs`` times.
* The objective is "completed" only when every item passed and every acceptance criterion is supported by that
  evidence; otherwise it is "partly done" or "failed", and the report says what is missing.
* State is saved after every step. An objective interrupted by a restart or the emergency stop is paused and
  can be resumed; finished items are kept.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from jarvis.automation.task_engine import FINAL as TASK_FINAL
from jarvis.automation.task_engine import Task, TaskCancelled, TaskHandle
from jarvis.core import events
from jarvis.objectives import model as M
from jarvis.security.permissions import EmergencyStop, Policy

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

DEFAULTS = {"parallel": 2, "max_items": 8, "max_repairs": 2, "item_timeout_min": 30, "ask_questions": True}
NOT_ALLOWED = ("JARVIS cannot spend money, buy, publish, post, send messages or e-mails, or trade real money. Parts "
               "of an objective that need those become drafts or step-by-step instructions for the user.")


def _json_obj(raw: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _strs(v: Any, limit: int, size: int = 300) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [str(x).strip()[:size] for x in v if str(x).strip()][:limit]


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


class ObjectiveEngine:
    def __init__(self, services: "Services"):
        self.s = services
        self.db = M.ObjectiveStore(services.store)
        self._lock = threading.RLock()
        self._running: str | None = None
        self._restore()

    # -- settings --------------------------------------------------------------------------------------
    def cfg(self) -> dict[str, Any]:
        out = dict(DEFAULTS)
        for k in DEFAULTS:
            v = self.s.settings.get(f"objectives.{k}", None)
            if v is not None:
                out[k] = v
        out["parallel"] = max(1, min(4, int(out["parallel"])))
        out["max_items"] = max(1, min(12, int(out["max_items"])))
        out["max_repairs"] = max(0, min(4, int(out["max_repairs"])))
        return out

    # -- persistence -----------------------------------------------------------------------------------
    def _restore(self) -> None:
        """Objectives that were running when JARVIS closed are paused (never resumed without the user)."""
        for obj in self.db.list(200, {M.RUNNING, M.QUEUED}):
            for it in obj["items"]:
                if it["status"] not in M.ITEM_FINAL:
                    it["status"] = M.PENDING
            obj["status"] = M.PAUSED
            self._log(obj, "JARVIS was closed while this objective was running. Say 'resume objective "
                           f"{obj['id']}' to continue; finished work items are kept.")
            self.db.save(obj)

    def get(self, oid: str) -> dict[str, Any] | None:
        return self.db.get(oid)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.list(limit)

    def _log(self, obj: dict[str, Any], text: str) -> None:
        obj["log"].append({"ts": time.time(), "phase": obj["phase"], "text": text[:1000]})
        obj["log"] = obj["log"][-200:]

    def _save(self, obj: dict[str, Any], note: str = "", tell: bool = False, speak: bool = False) -> None:
        if note:
            self._log(obj, note)
            self.s.activity("objectives", "objective", f"[{obj['id']}] {note}"[:500], obj.get("task_id") or None)
        self.db.save(obj)
        self.s.bus.publish(events.OBJECTIVE_UPDATED, id=obj["id"], status=obj["status"], phase=obj["phase"])
        if tell and note:
            orch = self.s.extras.get("orchestrator")
            if orch is not None:
                orch.reply(f"Objective {obj['id']}: {note}", "objectives", speak=speak)

    # -- user actions ------------------------------------------------------------------------------------
    def start(self, goal: str, source: str = "user", repeat_of: str = "") -> dict[str, Any]:
        goal = (goal or "").strip()
        if len(goal) < 8:
            raise ValueError("Describe the objective in a sentence or two.")
        obj = M.new_objective(goal, source, repeat_of)
        self.s.audit.record(source if source in ("user", "schedule") else "user", "objective.start", obj["id"],
                            detail=goal[:300])
        self._save(obj, "Objective received.")
        self._launch_next()
        return self.db.get(obj["id"]) or obj

    def resume(self, oid: str, answer: str = "") -> dict[str, Any]:
        obj = self._need(oid)
        if obj["status"] in (M.RUNNING, M.QUEUED):
            raise ValueError(f"Objective {oid} is already {obj['status']}.")
        if obj["status"] == M.COMPLETED:
            raise ValueError(f"Objective {oid} is already completed. Start a new one to do more.")
        if answer.strip():
            obj["clarifications"].append(answer.strip()[:1500])
        if obj["status"] == M.WAITING:
            if not answer.strip():
                obj["clarifications"].append("Proceed with your stated assumptions.")
            obj["understanding"] = None                    # re-read the objective with the answers
        for it in obj["items"]:                            # retry what didn't pass; passed items are kept
            if it["status"] in (M.ITEM_FAILED, M.SKIPPED, M.ITEM_CANCELLED) or it["status"] not in M.ITEM_FINAL:
                it.update(status=M.PENDING, attempts=0, verdict="", reason="", fix="")
        obj.update(status=M.QUEUED, error="", finished=None, criteria_results=[], summary="", next_steps=[])
        self.s.audit.record("user", "objective.resume", oid, detail=answer[:300])
        self._save(obj, "Resumed" + (" with your answer." if answer.strip() else "."))
        self._launch_next()
        return self.db.get(oid) or obj

    def cancel(self, oid: str) -> bool:
        obj = self._need(oid)
        if obj["status"] in M.FINAL:
            return False
        self.s.audit.record("user", "objective.cancel", oid)
        if obj["status"] == M.RUNNING and obj.get("task_id"):
            self.s.tasks.cancel(obj["task_id"])           # the run loop cancels its work items and saves
            for it in obj["items"]:
                for tid in it["task_ids"]:
                    self.s.tasks.cancel(tid)
            return True
        obj.update(status=M.CANCELLED, finished=time.time())
        self._save(obj, "Cancelled.")
        return True

    def delete(self, oid: str) -> bool:
        obj = self._need(oid)
        if obj["status"] in (M.RUNNING, M.QUEUED):
            raise ValueError("Cancel it first.")
        self.s.audit.record("user", "objective.delete", oid, decision="deleted", detail=obj["goal"][:300])
        ok = self.db.delete(oid)
        self.s.bus.publish(events.OBJECTIVE_UPDATED, id=oid, status="deleted", phase="")
        return ok

    def repeat(self, oid: str) -> dict[str, Any]:
        """Run a saved objective again as a new one (used by schedules)."""
        obj = self._need(oid)
        return self.start(obj["goal"], source="schedule", repeat_of=oid)

    def _need(self, oid: str) -> dict[str, Any]:
        obj = self.db.get(oid)
        if not obj:
            raise ValueError(f"There's no objective '{oid}'. Say 'objectives' to list them.")
        return obj

    # -- scheduling the run ------------------------------------------------------------------------------
    def _launch_next(self) -> None:
        """One objective runs at a time (its work items run in parallel); the rest wait in order."""
        with self._lock:
            if self._running:
                cur = self.db.get(self._running)
                if cur and cur["status"] == M.RUNNING:
                    return
                self._running = None
            queued = sorted(self.db.list(200, {M.QUEUED}), key=lambda o: o["created"])
            if not queued:
                return
            obj = queued[0]
            obj["status"] = M.RUNNING
            task = Task(f"Objective: {obj['goal']}"[:90], obj["goal"], "orchestrator", source="objective")
            obj["task_id"] = task.id
            self._running = obj["id"]
            self._save(obj, "Started.")
        self.s.tasks.submit(task, lambda h, oid=obj["id"]: self._run(h, oid),
                            on_done=lambda t, oid=obj["id"]: self._after(t, oid))

    def _after(self, task: Task, oid: str) -> None:
        """The run's task ended. If the run died before saving an outcome, record it; then start the next one."""
        obj = self.db.get(oid)
        if obj and obj["status"] == M.RUNNING:
            obj.update(status=M.FAILED, error=(task.error or f"the run ended ({task.status})")[:500],
                       finished=time.time())
            self._stop_items(obj)
            self._save(obj, f"Stopped: {obj['error']}", tell=True)
        with self._lock:
            if self._running == oid:
                self._running = None
        self._launch_next()

    # -- the run --------------------------------------------------------------------------------------
    def _run(self, h: TaskHandle, oid: str) -> str:
        obj = self._need(oid)
        try:
            provider = self._provider()
            obj["provider"] = getattr(provider, "name", "")
            if obj["understanding"] is None:
                if not self._understand(h, obj, provider):
                    h.step("Wait for the user's answer", lambda: (True, "questions asked", None))
                    return f"Objective {oid} is waiting for your answer."
            if obj["research_notes"] is None:
                self._research(h, obj)
            if not obj["items"]:
                self._plan(h, obj, provider)
            self._build(h, obj)
            verdict = self._review(h, obj, provider)
            self._present(h, obj, verdict)
            # the background task's own status follows the objective's: only a verified objective is "completed"
            h.step("Objective result", lambda: (obj["status"] == M.COMPLETED, M.STATUS_LABEL[obj["status"]], None))
            return obj["summary"]
        except (TaskCancelled, EmergencyStop) as e:
            stopped = isinstance(e, EmergencyStop) or self.s.security.stopped
            self._stop_items(obj, h)
            obj.update(status=M.PAUSED if stopped else M.CANCELLED, finished=None if stopped else time.time())
            self._save(obj, "Halted by the emergency stop. Say 'resume objective " + oid + "' when ready."
                       if stopped else "Cancelled.", tell=True)
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("objective %s failed", oid)
            self._stop_items(obj, h)
            obj.update(status=M.FAILED, error=f"{type(e).__name__}: {e}"[:500], finished=time.time())
            self._save(obj, f"Stopped: {obj['error']}", tell=True)
            raise

    def _provider(self):
        router = self.s.router
        def pick():                       # objectives are hard jobs: the user's stronger model when set and usable
            hard = router.complex_provider() if hasattr(router, "complex_provider") else None
            return hard or router.active_provider()

        p = pick() if router else None
        if p is None and router is not None:
            router.refresh()
            p = pick()
        if p is None:
            raise RuntimeError("No AI model is available, so I can't plan or check the work. Add a key on the "
                               "Providers page or start Ollama.")
        return p

    def _ask(self, h: TaskHandle, system: str, prompt: str, provider, complexity: str = "complex",
             check: Callable[[dict], bool] | None = None) -> dict[str, Any]:
        """One JSON answer from the model, validated; one corrective retry, then the user's fallback order (which
        never includes a paid provider unless they allowed it)."""
        from jarvis.integrations.llm.base import LLMError

        router = self.s.router
        providers = [provider] + (list(router.fallbacks(provider)) if hasattr(router, "fallbacks") else [])
        last: Exception | None = None
        for p in providers:
            ask = prompt
            for _ in range(2):
                h.check()
                try:
                    raw = p.complete_json(system, ask, complexity)
                except LLMError as e:
                    last = e
                    break
                data = _json_obj(raw)
                if data and (check is None or check(data)):
                    return data
                ask = (prompt + "\n\nYour previous reply was not one valid JSON object in the requested format. "
                                "Reply with that JSON object only.")
        if last is not None:
            log.warning("objective model call failed: %s", last)
        return {}

    # -- 1. understand ------------------------------------------------------------------------------------
    def _understand(self, h: TaskHandle, obj: dict, provider) -> bool:
        obj["phase"] = "understand"
        self._save(obj, M.PHASE_LABEL["understand"] + "…")
        clar = "".join(f"\n- {c}" for c in obj["clarifications"])
        prompt = (
            f"Objective from the user: {obj['goal']}\n" + (f"The user's answers and notes:{clar}\n" if clar else "")
            + "\nReturn one JSON object:\n"
            '{"summary": "one sentence: what the finished result is",\n'
            ' "deliverables": ["concrete things that will exist when done: files, reports, scripts, schedules"],\n'
            ' "criteria": ["2 to 5 acceptance criteria, each checkable from tool output, e.g. \'tests in X pass\', '
            '\'report saved in data/workspace with cited sources\'"],\n'
            ' "constraints": ["limits to respect, and points that need the user\'s approval"],\n'
            ' "assumptions": ["sensible defaults you chose instead of asking"],\n'
            ' "questions": ["ONLY questions that block all progress: a missing credential, spending money, '
            'publishing, or a choice only the user can make. Usually empty."],\n'
            ' "research": ["0 to 3 questions to look up before planning; empty if the requirements are clear"]}\n'
            f"Rules: {NOT_ALLOWED} Everything must be doable on this Windows PC with local tools, a code sandbox "
            "and the web. Prefer assumptions to questions.")
        data = h.step("Understand the objective", lambda: (True, "", self._ask(
            h, "You turn a user's objective into a precise brief for an autonomous assistant. Reply with one JSON "
               "object only.", prompt, provider, check=lambda d: bool(_strs(d.get("criteria"), 6))))) or {}
        u = {"summary": _clip(str(data.get("summary") or obj["goal"]), 400),
             "deliverables": _strs(data.get("deliverables"), 8),
             "criteria": _strs(data.get("criteria"), 6),
             "constraints": _strs(data.get("constraints"), 8),
             "assumptions": _strs(data.get("assumptions"), 8),
             "questions": _strs(data.get("questions"), 4),
             "research": _strs(data.get("research"), 3)}
        if not u["criteria"]:
            u["criteria"] = [f"The result does what was asked: {_clip(obj['goal'], 200)}"]
            self._log(obj, "The model gave no usable acceptance criteria, so the objective itself is the criterion.")
        obj["understanding"] = u
        if u["questions"] and not obj["clarifications"] and self.cfg()["ask_questions"]:
            obj["status"] = M.WAITING
            qs = "\n".join(f"- {q}" for q in u["questions"])
            self._save(obj, f"I need your decision before I start:\n{qs}\nAnswer with 'objective {obj['id']}: "
                            f"<your answer>', or say 'continue objective {obj['id']}' to go ahead with my "
                            "assumptions.", tell=True, speak=True)
            return False
        crit = "\n".join(f"- {c}" for c in u["criteria"])
        self._save(obj, f"Understood: {u['summary']}\nI'll check the result against:\n{crit}", tell=True)
        return True

    # -- 2. research ----------------------------------------------------------------------------------------
    def _research(self, h: TaskHandle, obj: dict) -> None:
        qs = obj["understanding"]["research"]
        if not qs:
            obj["research_notes"] = ""
            self.db.save(obj)
            return
        obj["phase"] = "research"
        self._save(obj, M.PHASE_LABEL["research"] + ": " + "; ".join(qs))
        prompt = ("Answer these questions briefly for the objective below, citing the URL of each source. A short "
                  "answer from one or two good sources is enough; don't write a full report.\n"
                  + "\n".join(f"- {q}" for q in qs) + f"\n\nObjective: {obj['goal']}")
        t = self._submit(obj, "research", "Research the requirements", prompt)
        self._wait(h, [t])
        done = self.s.tasks.tasks[t.id]
        obj["research_notes"] = _clip(done.result, 4000) if done.status not in ("failed", "cancelled") else ""
        self._save(obj, "Research done." if obj["research_notes"] else
                   f"Research didn't succeed ({done.error or done.status}); planning without it.")

    # -- 3. plan ---------------------------------------------------------------------------------------------
    def catalog(self) -> str:
        from jarvis.agents.registry import AGENTS

        lines = []
        for name, spec in AGENTS.items():
            if name == "orchestrator":
                continue
            ask, _ = self._approval(spec.tools)
            lines.append(f"- {name}: {spec.description}. Tools: {', '.join(spec.tools)}."
                         + (f" Need the user's approval: {', '.join(ask)}." if ask else ""))
        return "\n".join(lines)

    def _approval(self, tools: list[str]) -> tuple[list[str], list[str]]:
        """Which of these tools will ask the user first, and which are refused, under the current policy."""
        ask, denied = [], []
        for name in tools:
            t = self.s.tools.get(name)
            if t is None:
                continue
            if callable(t.risk):            # risk depends on the arguments (e.g. writing outside the workspace)
                try:
                    risk = t.risk({})
                except Exception:  # noqa: BLE001
                    ask.append(name)
                    continue
            else:
                risk = t.risk
            pol = self.s.security.effective_policy(name, risk)
            if pol == Policy.DENY:
                denied.append(name)
            elif pol == Policy.ASK or (t.force_ask is not None):
                ask.append(name)
        return ask, denied

    def _plan(self, h: TaskHandle, obj: dict, provider) -> None:
        from jarvis.agents.registry import AGENTS, route

        cfg = self.cfg()
        obj["phase"] = "plan"
        self._save(obj, M.PHASE_LABEL["plan"] + "…")
        u = obj["understanding"]
        out_dir = f"data/workspace/objectives/{obj['id']}"
        prompt = (
            f"Objective: {obj['goal']}\nBrief: {u['summary']}\nDeliverables: {'; '.join(u['deliverables'])}\n"
            f"Acceptance criteria: {'; '.join(u['criteria'])}\nConstraints: {'; '.join(u['constraints'])}\n"
            f"Assumptions: {'; '.join(u['assumptions'])}\n"
            + (f"User's notes: {'; '.join(obj['clarifications'])}\n" if obj["clarifications"] else "")
            + (f"Research notes:\n{obj['research_notes']}\n" if obj["research_notes"] else "")
            + f"\nAgents (each works alone with only its own tools):\n{self.catalog()}\n\n"
            'Return one JSON object: {"items": [{"id": 1, "title": "short title", "agent": "engineer", '
            '"instructions": "exactly what to do, and where to save results", "tools": ["tool names it will use"], '
            '"depends_on": [], "check": "how to verify this item from tool output"}]}\n'
            f"Rules: 1 to {cfg['max_items']} items, one agent each. Items with no dependency run in parallel, so add "
            "depends_on (earlier ids only) only when an item needs another's result. Save files under "
            f"{out_dir} (documents) or the code sandbox (code). Where possible the last item tests the result end "
            f"to end. {NOT_ALLOWED}")

        def ok(d: dict) -> bool:
            return isinstance(d.get("items"), list) and any(isinstance(x, dict) for x in d["items"])

        data = h.step("Plan the work", lambda: (True, "", self._ask(h, "You plan work for a team of software "
                      "agents. Reply with one JSON object only.", prompt, provider, check=ok))) or {}
        items: list[dict] = []
        idmap: dict[Any, int] = {}
        for raw in [x for x in (data.get("items") or []) if isinstance(x, dict)][: cfg["max_items"]]:
            agent = str(raw.get("agent", "")).strip().lower()
            if agent not in AGENTS or agent == "orchestrator":
                agent = route(str(raw.get("instructions", "")) + " " + str(raw.get("title", "")))
                agent = agent if agent != "orchestrator" else "research"
            instr = str(raw.get("instructions") or raw.get("title") or "").strip()
            if not instr:
                continue
            n = len(items) + 1
            idmap[raw.get("id", n)] = n
            idmap[str(raw.get("id", n))] = n
            deps = []
            for d in raw.get("depends_on") or []:
                j = idmap.get(d, idmap.get(str(d)))
                if j is not None and j < n and j not in deps:      # earlier items only: no cycles
                    deps.append(j)
            tools = [t for t in _strs(raw.get("tools"), 12, 60) if t in AGENTS[agent].tools]
            ask, denied = self._approval(tools)
            items.append(M.new_item(n, str(raw.get("title") or instr)[:120], agent, instr,
                                    str(raw.get("check") or "The instructions were carried out, shown by tool output."),
                                    deps, tools, ask, denied))
        if not items:
            agent = route(obj["goal"])
            agent = agent if agent != "orchestrator" else "research"
            items = [M.new_item(1, _clip(obj["goal"], 100), agent, obj["goal"], "; ".join(u["criteria"]), [], [], [],
                                [])]
            self._log(obj, "The model's plan wasn't usable, so the whole objective is one work item.")
        obj["items"] = items
        lines = []
        for it in items:
            extra = f" (after {', '.join(map(str, it['depends_on']))})" if it["depends_on"] else ""
            appr = f" - will ask your approval for {', '.join(it['needs_approval'])}" if it["needs_approval"] else ""
            lines.append(f"{it['id']}. {it['title']} [{it['agent']}]{extra}{appr}")
        h.set_plan([f"{it['id']}. {it['title']}" for it in items])
        self._save(obj, "Plan:\n" + "\n".join(lines), tell=True)

    # -- 4-6. build, test, diagnose, improve -------------------------------------------------------------------
    def _submit(self, obj: dict, agent: str, title: str, prompt: str) -> Task:
        from jarvis.agents.base import run_agent
        from jarvis.agents.registry import AGENTS

        spec = AGENTS[agent]
        if spec.complexity != "complex":
            spec = type(spec)(**{**spec.__dict__, "complexity": "complex"})
        task = Task(f"[{obj['id']}] {title}"[:90], prompt, spec.name, source="objective")
        orch = self.s.extras.get("orchestrator")

        def runner(h: TaskHandle) -> str:
            if orch is not None:                       # same provider failover as chat tasks
                return orch._run_with_failover(spec, prompt, h, None, None)
            return run_agent(self.s, spec, prompt, h)

        return self.s.tasks.submit(task, runner)

    def _wait(self, h: TaskHandle, tasks: list[Task], timeout_s: float | None = None) -> None:
        t0 = time.time()
        while any(self.s.tasks.tasks[t.id].status not in TASK_FINAL for t in tasks):
            try:
                h.check()
            except (TaskCancelled, EmergencyStop):
                for t in tasks:
                    self.s.tasks.cancel(t.id)
                raise
            if timeout_s and time.time() - t0 > timeout_s:
                for t in tasks:
                    self.s.tasks.cancel(t.id)
            time.sleep(0.2)

    def _item_prompt(self, obj: dict, it: dict) -> str:
        u = obj["understanding"]
        deps = []
        for d in it["depends_on"]:
            dep = obj["items"][d - 1]
            deps.append(f"[Result of step {d}: {dep['title']}]\n{_clip(dep['report'], 1500)}")
        parts = [f"You are doing one step of a larger objective.\nObjective: {obj['goal']}\nWhole result: "
                 f"{u['summary']}\n\nYour step ({it['id']}/{len(obj['items'])}): {it['title']}\n{it['instructions']}",
                 f"Your work will be checked against: {it['check']}. The check uses your tool calls and their output, "
                 "so do the work with your tools and verify it (run, test, read back) before you finish.",
                 f"Save files under data/workspace/objectives/{obj['id']} or the code sandbox. {NOT_ALLOWED}"]
        if obj["clarifications"]:
            parts.append("The user's notes: " + "; ".join(obj["clarifications"]))
        if deps:
            parts.append("\n\n".join(deps))
        if it["attempts"] > 0 and it["reason"]:
            parts.append(f"[Attempt {it['attempts']} did not pass the check.]\nReviewer: {it['reason']}\n"
                         f"What to change: {it['fix'] or 'fix what failed'}\n{self._failed_steps(it)}\n"
                         "Inspect the current state first, keep what already works, and fix only what failed.")
        parts.append("Finish with a short report: what you did, where the results are, and how you verified them.")
        return "\n\n".join(parts)

    def _failed_steps(self, it: dict) -> str:
        from jarvis.agents.base import recovery_hint

        if not it["task_ids"]:
            return ""
        t = self.s.tasks.tasks.get(it["task_ids"][-1])
        bad = [s for s in (t.steps if t else []) if s.status == "failed"][-4:]
        return "\n".join(f"- {s.description}: {_clip(s.output, 300)} -> {recovery_hint(s.output)}" for s in bad)

    def _evidence(self, task: Task) -> str:
        steps = task.steps[-14:]
        if not steps:
            return "(The agent used no tools.)"
        lines = []
        for s in steps:
            args = json.dumps(s.args, default=str)[:200] if s.args else ""
            ver = "" if s.verified is None else (" [verified]" if s.verified else " [NOT verified]")
            ver += f" {s.verification}" if s.verification else ""
            lines.append(f"- {s.description} {args} -> {s.status}{ver}: {_clip(s.output, 500)}")
        return "\n".join(lines)

    def _check_item(self, h: TaskHandle, obj: dict, it: dict, task: Task, provider) -> None:
        """Decide from evidence whether the item's check passed."""
        it["report"] = _clip(task.result, 3000)
        if task.status in ("failed", "cancelled", "interrupted"):
            it.update(verdict="failed", reason=f"The agent's task {task.status}: {task.error or 'no detail'}"[:500],
                      fix="Find out why it failed and take a different approach.")
            return
        it["status"] = M.CHECKING
        self._save(obj)
        prompt = (f"Work item: {it['title']}\nInstructions: {it['instructions']}\nCheck: {it['check']}\n\n"
                  f"Agent's final report:\n{_clip(task.result, 2500)}\n\nEvidence (the agent's tool calls, in order):\n"
                  f"{self._evidence(task)}\n\n"
                  'Return one JSON object: {"passed": true or false, "reason": "one or two sentences citing the '
                  'evidence", "fix": "if not passed: what must be done differently"}\n'
                  "Judge only from the evidence. A claim in the report that no tool output supports does not count, "
                  "except for items whose result is text written in the report itself (a plan, a draft, an answer).")
        data = h.step(f"Check step {it['id']}: {it['title']}"[:120], lambda: (True, "", self._ask(
            h, "You are a strict reviewer of an AI agent's work. Reply with one JSON object only.", prompt, provider,
            check=lambda d: isinstance(d.get("passed"), bool)))) or {}
        if not isinstance(data.get("passed"), bool):
            it.update(verdict="unverified", reason="The reviewer gave no usable verdict, so this step isn't confirmed.",
                      fix="Make the result easy to verify: run it, test it, or read it back.")
            return
        it.update(verdict="passed" if data["passed"] else "failed", reason=_clip(str(data.get("reason", "")), 500),
                  fix=_clip(str(data.get("fix", "")), 500))

    def _build(self, h: TaskHandle, obj: dict) -> None:
        cfg = self.cfg()
        provider = self._provider()
        obj["phase"] = "build"
        self._save(obj, M.PHASE_LABEL["build"] + "…")
        running: dict[int, Task] = {}
        by_id = {it["id"]: it for it in obj["items"]}
        timeout = float(cfg["item_timeout_min"]) * 60
        timed_out: set[int] = set()
        while True:
            h.check()
            for it in obj["items"]:                           # a failed dependency skips its dependents
                if it["status"] == M.PENDING and any(by_id[d]["status"] in (M.ITEM_FAILED, M.SKIPPED, M.ITEM_CANCELLED)
                                                     for d in it["depends_on"]):
                    it.update(status=M.SKIPPED, reason="Skipped: a step it depends on did not pass.")
                    self._save(obj, f"Step {it['id']} skipped (a step it depends on did not pass).")
            ready = [it for it in obj["items"] if it["status"] == M.PENDING
                     and all(by_id[d]["status"] == M.PASSED for d in it["depends_on"])]
            for it in ready[: max(0, cfg["parallel"] - len(running))]:
                it["status"] = M.ITEM_RUNNING if it["attempts"] == 0 else M.REPAIRING
                it["started"] = it["started"] or time.time()
                task = self._submit(obj, it["agent"], it["title"], self._item_prompt(obj, it))
                it["task_ids"].append(task.id)
                running[it["id"]] = task
                self._save(obj, (f"Step {it['id']} started" if it["attempts"] == 0 else
                                 f"Step {it['id']}: attempt {it['attempts'] + 1}") + f" [{it['agent']}]: {it['title']}")
            if not running:
                break
            finished = [i for i, t in running.items() if self.s.tasks.tasks[t.id].status in TASK_FINAL]
            for i, t in running.items():                       # a step that runs too long is stopped
                if i not in finished and i not in timed_out and time.time() - t.created > timeout:
                    timed_out.add(i)
                    self.s.tasks.cancel(t.id)
                    self._log(obj, f"Step {i} took longer than {cfg['item_timeout_min']} min and was stopped.")
            if not finished:
                try:
                    h.check()
                except (TaskCancelled, EmergencyStop):
                    for t in running.values():
                        self.s.tasks.cancel(t.id)
                    raise
                time.sleep(0.3)
                continue
            for i in finished:
                it, task = by_id[i], self.s.tasks.tasks[running.pop(i).id]
                self._check_item(h, obj, it, task, provider)
                it["attempts"] += 1
                if it["verdict"] == "passed":
                    it.update(status=M.PASSED, finished=time.time())
                    self._save(obj, f"Step {i} passed its check: {it['reason']}", tell=True)
                elif it["attempts"] <= cfg["max_repairs"] and task.status != "cancelled" and i not in timed_out:
                    it["status"] = M.PENDING                     # diagnose and improve: run again with the review
                    self._save(obj, f"Step {i} did not pass ({it['reason']}). Diagnosing and trying again.", tell=True)
                else:
                    it.update(status=M.ITEM_FAILED if task.status != "cancelled" else M.ITEM_CANCELLED,
                              finished=time.time())
                    self._save(obj, f"Step {i} failed after {it['attempts']} attempt(s): {it['reason']}", tell=True)

    def _stop_items(self, obj: dict, h: TaskHandle | None = None) -> None:
        for it in obj["items"]:
            if it["status"] not in M.ITEM_FINAL:
                for tid in it["task_ids"]:
                    self.s.tasks.cancel(tid)
                it["status"] = M.PENDING            # resumable

    # -- 7. review and present ---------------------------------------------------------------------------------
    def _review(self, h: TaskHandle, obj: dict, provider) -> str:
        obj["phase"] = "review"
        self._save(obj, M.PHASE_LABEL["review"] + " against the acceptance criteria…")
        crit = obj["understanding"]["criteria"]
        passed = [it for it in obj["items"] if it["status"] == M.PASSED]
        results = [{"criterion": c, "met": False, "evidence": "No step passed its check."} for c in crit]
        summary, nxt = "", []
        if passed:
            steps = "\n\n".join(f"Step {it['id']} ({it['status']}): {it['title']}\nReviewer: {it['reason']}\n"
                                f"Report: {_clip(it['report'], 800)}" for it in obj["items"])
            prompt = (f"Objective: {obj['goal']}\nAcceptance criteria:\n" + "\n".join(f"- {c}" for c in crit)
                      + f"\n\nSteps and their reviewed results:\n{steps}\n\n"
                      'Return one JSON object: {"criteria": [{"criterion": "...", "met": true or false, "evidence": '
                      '"which step shows it"}], "summary": "2 or 3 sentences for the user, saying plainly what is and '
                      'isn\'t done", "next_steps": ["what the user should do next, if anything"]}\n'
                      "A criterion is met only if a step that PASSED its check shows it.")
            data = h.step("Check the acceptance criteria", lambda: (True, "", self._ask(
                h, "You are a strict reviewer. Reply with one JSON object only.", prompt, provider,
                check=lambda d: isinstance(d.get("criteria"), list)))) or {}
            got = [c for c in (data.get("criteria") or []) if isinstance(c, dict)]
            for i, r in enumerate(results):
                match = next((g for g in got if str(g.get("criterion", "")).strip().lower() == r["criterion"].lower()),
                             got[i] if i < len(got) else None)
                if match is None:
                    r["evidence"] = "The reviewer didn't assess this criterion, so it isn't confirmed."
                    continue
                r["met"] = match.get("met") is True
                r["evidence"] = _clip(str(match.get("evidence", "")), 400) or ("(no evidence given)" if r["met"] else "")
                if r["met"] and r["evidence"] == "(no evidence given)":
                    r["met"] = False                               # an unsupported "met" doesn't count
            summary = _clip(str(data.get("summary", "")), 800)
            nxt = _strs(data.get("next_steps"), 6)
        obj["criteria_results"], obj["next_steps"] = results, nxt
        all_items = all(it["status"] == M.PASSED for it in obj["items"])
        all_met = all(r["met"] for r in results)
        # the final status is set only once the report exists (_present), so nobody sees a finished objective
        # without its report
        verdict = M.COMPLETED if all_items and all_met else (M.PARTIAL if passed else M.FAILED)
        if not summary:
            summary = f"{len(passed)} of {len(obj['items'])} steps passed their checks."
        obj["summary"] = summary
        self._save(obj)
        return verdict

    def report_markdown(self, obj: dict, status: str | None = None) -> str:
        u = obj["understanding"] or {}
        lines = [f"# Objective {obj['id']}", "", f"**Goal:** {obj['goal']}", "",
                 f"**Status:** {M.STATUS_LABEL[status or obj['status']]}", "", obj["summary"], "", "## Acceptance criteria", ""]
        for r in obj["criteria_results"]:
            lines.append(f"- {'✅ met' if r['met'] else '❌ not met'}: {r['criterion']}  \n  Evidence: {r['evidence']}")
        lines += ["", "## Steps", ""]
        for it in obj["items"]:
            lines.append(f"### {it['id']}. {it['title']} ({it['status']}, {it['attempts']} attempt(s), {it['agent']})")
            lines.append(f"Check: {it['check']}  \nReviewer: {it['reason'] or '-'}")
            if it["needs_approval"]:
                lines.append(f"Needed your approval for: {', '.join(it['needs_approval'])}")
            lines += ["", it["report"] or "(no report)", ""]
        if u.get("assumptions"):
            lines += ["## Assumptions", ""] + [f"- {a}" for a in u["assumptions"]] + [""]
        if obj["next_steps"]:
            lines += ["## Next steps", ""] + [f"- {s}" for s in obj["next_steps"]] + [""]
        lines += [f"_Provider: {obj.get('provider') or '?'} · generated {time.strftime('%Y-%m-%d %H:%M')}_"]
        return "\n".join(lines)

    def _present(self, h: TaskHandle, obj: dict, verdict: str) -> None:
        from jarvis.core.config import WORKSPACE_DIR

        obj["phase"] = "present"
        folder = Path(WORKSPACE_DIR) / "objectives" / obj["id"]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "REPORT.md"
        path.write_text(self.report_markdown(obj, verdict), encoding="utf-8")
        obj.update(report_path=str(path), status=verdict, finished=time.time())
        unmet = [r["criterion"] for r in obj["criteria_results"] if not r["met"]]
        msg = (f"{M.STATUS_LABEL[obj['status']].capitalize()}. {obj['summary']}"
               + (f"\nNot confirmed: {'; '.join(unmet)}" if unmet and obj["status"] != M.COMPLETED else "")
               + (f"\nNext: {'; '.join(obj['next_steps'])}" if obj["next_steps"] else "")
               + f"\nReport: {path}")
        self._save(obj, msg, tell=True, speak=True)
        if obj["source"] == "schedule":
            self.s.notify(f"Objective {obj['id']} {M.STATUS_LABEL[obj['status']]}", obj["goal"][:200])

    # -- summaries ---------------------------------------------------------------------------------------------
    def text(self, obj: dict) -> str:
        c = M.counts(obj)
        n = len(obj["items"])
        head = (f"Objective {obj['id']} ({M.STATUS_LABEL[obj['status']]}, {M.PHASE_LABEL.get(obj['phase'], '')}): "
                f"{_clip(obj['goal'], 160)}")
        lines = [head]
        if n:
            lines.append(f"Steps: {c.get(M.PASSED, 0)}/{n} passed" + "".join(
                f", {c[k]} {k}" for k in (M.ITEM_RUNNING, M.REPAIRING, M.CHECKING, M.ITEM_FAILED, M.SKIPPED) if c.get(k)))
            for it in obj["items"]:
                lines.append(f"  {it['id']}. [{it['status']}] {it['title']} ({it['agent']})"
                             + (f" - {_clip(it['reason'], 140)}" if it["reason"] else ""))
        if obj["status"] == M.WAITING and obj["understanding"]:
            lines.append("Questions: " + " | ".join(obj["understanding"]["questions"]))
        if obj["summary"]:
            lines.append(obj["summary"])
        if obj["report_path"]:
            lines.append(f"Report: {obj['report_path']}")
        if obj["error"]:
            lines.append(f"Error: {obj['error']}")
        return "\n".join(lines)

    def list_text(self, limit: int = 10) -> str:
        objs = self.list(limit)
        if not objs:
            return ("No objectives yet. Say 'objective: <what you want done>' and I'll plan it, do it with the "
                    "specialist agents, check every step and report back.")
        return "\n".join(f"{o['id']}  {M.STATUS_LABEL[o['status']]:<20} {_clip(o['goal'], 90)}" for o in objs)


def get_objectives(services: "Services") -> ObjectiveEngine:
    eng = services.extras.get("objectives")
    if eng is None:
        eng = services.extras["objectives"] = ObjectiveEngine(services)
    return eng
