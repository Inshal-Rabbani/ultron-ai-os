"""Autonomous task engine: plan -> authorize -> execute -> verify -> recover -> report.

Two kinds of task:
* plan tasks   - an explicit list of tool steps (with dependencies). Independent steps run
                 in parallel; recoverable failures are retried with backoff.
* runner tasks - a callable (usually an LLM agent loop) that records its own steps
                 through TaskHandle.

A task only ends COMPLETED when every state-changing step reported verified=True;
otherwise it ends UNVERIFIED (done, but not confirmed) or FAILED.
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from jarvis.core import events
from jarvis.core.tools import ToolResult, execute_tool
from jarvis.security.permissions import EmergencyStop

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

QUEUED, PLANNING, RUNNING, VERIFYING = "queued", "planning", "running", "verifying"
COMPLETED, UNVERIFIED, FAILED, CANCELLED, INTERRUPTED = "completed", "unverified", "failed", "cancelled", "interrupted"
FINAL = {COMPLETED, UNVERIFIED, FAILED, CANCELLED, INTERRUPTED}


class TaskCancelled(Exception):
    pass


@dataclass
class Step:
    description: str
    tool: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: list[int] = field(default_factory=list)
    max_retries: int = 2
    id: int = 0
    status: str = "pending"  # pending | running | done | failed | skipped
    output: str = ""
    verified: bool | None = None
    verification: str = ""
    attempts: int = 0
    started: float | None = None
    finished: float | None = None


@dataclass
class Task:
    title: str
    objective: str = ""
    agent: str = "orchestrator"
    source: str = "user"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    status: str = QUEUED
    steps: list[Step] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    result: str = ""
    error: str = ""
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    finished: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TaskHandle:
    """Given to runner callables so they can record steps and observe cancellation."""

    def __init__(self, engine: "TaskEngine", task: Task, cancel: threading.Event):
        self.engine, self.task, self._cancel = engine, task, cancel

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set() or self.engine.services.security.stopped

    def check(self) -> None:
        self.engine.services.security.check_stop()
        if self._cancel.is_set():
            raise TaskCancelled()

    def set_status(self, status: str) -> None:
        self.task.status = status
        self.engine._changed(self.task)

    def set_plan(self, plan: list[str]) -> None:
        self.task.plan = plan
        self.engine._changed(self.task)

    def step(self, description: str, fn, *, verify=None):
        """Run fn() as a recorded non-tool step (e.g. 'Analyse sources'). fn returns (ok, output, value).
        verify(value) -> (bool, str) optionally checks the result. Returns value; raises nothing on failure."""
        self.check()
        st = Step(description, None, {}, id=len(self.task.steps) + 1)
        st.status, st.started, st.attempts = "running", time.time(), 1
        self.task.steps.append(st)
        self.engine._changed(self.task)
        value = None
        try:
            ok, output, value = fn()
            st.output = str(output or "")[:2000]
            if ok and verify is not None:
                st.verified, st.verification = verify(value)
            st.status = "done" if ok else "failed"
        except TaskCancelled:
            st.status = "failed"
            raise
        except Exception as e:  # recorded, never crashes the whole task
            log.exception("step failed: %s", description)
            st.status, st.output = "failed", f"{type(e).__name__}: {e}"[:2000]
        st.finished = time.time()
        self.engine._changed(self.task)
        return value

    def run_tool(self, name: str, args: dict, description: str | None = None) -> ToolResult:
        """Execute a tool as a recorded step of this task."""
        self.check()
        step = Step(description or name, name, args, id=len(self.task.steps) + 1)
        step.status, step.started, step.attempts = "running", time.time(), 1
        self.task.steps.append(step)
        self.engine._changed(self.task)
        result = execute_tool(self.engine.services, name, args, self.task.agent, self.task.id)
        step.output, step.verified, step.verification = result.output[:2000], result.verified, result.verification
        step.status = "done" if result.ok else "failed"
        step.finished = time.time()
        self.engine._changed(self.task)
        return result


class TaskEngine:
    def __init__(self, services: "Services", max_workers: int = 4):
        self.services = services
        self.pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="task")
        self.tasks: dict[str, Task] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._futures: dict[str, Future] = {}
        self._lock = threading.RLock()
        self._restore()

    # -- persistence -------------------------------------------------------
    def _restore(self) -> None:
        for row in self.services.store.load_tasks(limit=100):
            d = row["data"]
            steps = [Step(**s) for s in d.pop("steps", [])]
            try:
                t = Task(**{k: v for k, v in d.items() if k in Task.__dataclass_fields__}, steps=steps)
            except TypeError:
                continue
            if t.status not in FINAL:
                t.status, t.error = INTERRUPTED, "JARVIS was closed while this task was running."
                self.services.store.save_task(t.id, t.title, t.status, t.to_dict())
            self.tasks[t.id] = t

    def _changed(self, task: Task) -> None:
        task.updated = time.time()
        try:
            self.services.store.save_task(task.id, task.title, task.status, task.to_dict())
        except Exception:
            log.exception("persist task failed")
        self.services.bus.publish(events.TASK_UPDATED, task=task.to_dict())

    # -- public API --------------------------------------------------------
    def submit(self, task: Task, runner: Callable[[TaskHandle], str] | None = None,
               on_done: Callable[[Task], None] | None = None) -> Task:
        """Queue a task. Either provide steps on the task (plan task) or a runner callable."""
        cancel = threading.Event()
        for i, s in enumerate(task.steps, 1):
            s.id = s.id or i
        with self._lock:
            self.tasks[task.id] = task
            self._cancel[task.id] = cancel
        self._changed(task)
        self.services.activity(task.agent, "task", f"Task queued: {task.title}", task.id)
        fut = self.pool.submit(self._run, task, runner, cancel, on_done)
        with self._lock:
            self._futures[task.id] = fut
        return task

    def wait(self, task_id: str, timeout: float | None = None) -> Task:
        fut = self._futures.get(task_id)
        if fut:
            fut.result(timeout=timeout)
        return self.tasks[task_id]

    def cancel(self, task_id: str) -> bool:
        ev = self._cancel.get(task_id)
        t = self.tasks.get(task_id)
        if not ev or not t or t.status in FINAL:
            return False
        ev.set()
        self.services.activity(t.agent, "task", f"Cancellation requested: {t.title}", task_id)
        return True

    def cancel_all(self) -> int:
        return sum(1 for tid in list(self.tasks) if self.cancel(tid))

    def active(self) -> list[Task]:
        return [t for t in self.tasks.values() if t.status not in FINAL]

    def shutdown(self) -> None:
        self.cancel_all()
        self.pool.shutdown(wait=False, cancel_futures=True)

    # -- execution ---------------------------------------------------------
    def _run(self, task: Task, runner: Callable[[TaskHandle], str] | None, cancel: threading.Event,
             on_done: Callable[[Task], None] | None = None) -> None:
        handle = TaskHandle(self, task, cancel)
        try:
            handle.check()
            if runner is not None:
                task.status = RUNNING
                self._changed(task)
                task.result = runner(handle) or ""
            else:
                self._run_plan(task, handle)
            handle.check()
            self._finalize(task)
        except TaskCancelled:
            task.status, task.error = CANCELLED, "Cancelled by user."
        except EmergencyStop:
            task.status, task.error = CANCELLED, "Halted by emergency stop."
        except Exception as e:
            log.error("Task %s crashed: %s", task.id, traceback.format_exc())
            task.status, task.error = FAILED, f"{type(e).__name__}: {e}"
        finally:
            task.finished = time.time()
            self._changed(task)
            verb = {COMPLETED: "completed (verified)", UNVERIFIED: "finished but not fully verified"}.get(task.status, task.status)
            self.services.activity(task.agent, "task", f"Task {verb}: {task.title}" + (f" - {task.error}" if task.error else ""), task.id)
            if task.source in ("schedule", "background"):
                self.services.notify(f"Task {verb}", task.title)
            if on_done:
                try:
                    on_done(task)
                except Exception:
                    log.exception("on_done callback failed for %s", task.id)

    def _finalize(self, task: Task) -> None:
        task.status = VERIFYING
        self._changed(task)
        failed = [s for s in task.steps if s.status in ("failed", "skipped")]
        done = [s for s in task.steps if s.status == "done"]
        unverified = [s for s in done if s.verified is False]
        if task.steps and not done:
            task.status = FAILED
            task.error = task.error or f"All {len(failed)} step(s) failed."
        elif failed or unverified:
            task.status = UNVERIFIED
            notes = []
            if failed:
                notes.append(f"{len(failed)} step(s) failed")
            if unverified:
                notes.append(f"{len(unverified)} step(s) could not be verified")
            task.error = task.error or "; ".join(notes)
        else:
            task.status = COMPLETED

    def _run_plan(self, task: Task, handle: TaskHandle) -> None:
        """Run explicit steps honouring depends_on; independent ready steps run in parallel."""
        task.status = RUNNING
        task.plan = task.plan or [s.description for s in task.steps]
        self._changed(task)
        by_id = {s.id: s for s in task.steps}
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix=f"step-{task.id}") as pool:
            while True:
                handle.check()
                pending = [s for s in task.steps if s.status == "pending"]
                if not pending:
                    break
                ready, blocked = [], []
                for s in pending:
                    deps = [by_id.get(d) for d in s.depends_on]
                    if any(d is None or d.status in ("failed", "skipped") for d in deps):
                        blocked.append(s)
                    elif all(d.status == "done" for d in deps):
                        ready.append(s)
                for s in blocked:
                    s.status, s.output = "skipped", "Skipped: a step it depends on did not succeed."
                if not ready:
                    if blocked:
                        self._changed(task)
                        continue
                    break
                futures = [pool.submit(self._run_step, task, s, handle) for s in ready]
                for f in futures:
                    f.result()
        outputs = [f"{s.id}. {s.description}: {s.status}" + (f" ({s.verification})" if s.verification else "") for s in task.steps]
        task.result = "\n".join(outputs)

    def _run_step(self, task: Task, step: Step, handle: TaskHandle) -> None:
        step.status, step.started = "running", time.time()
        self._changed(task)
        result = ToolResult(False, "not run")
        for attempt in range(1, step.max_retries + 2):
            handle.check()
            step.attempts = attempt
            result = execute_tool(self.services, step.tool or "", step.args, task.agent, task.id)
            if result.ok or not result.recoverable or attempt > step.max_retries:
                break
            delay = min(2 ** (attempt - 1), 8)
            self.services.activity(task.agent, "retry", f"Step {step.id} failed ({result.output[:120]}); retry {attempt}/{step.max_retries} in {delay}s", task.id)
            for _ in range(int(delay * 10)):
                handle.check()
                time.sleep(0.1)
        step.output, step.verified, step.verification = result.output[:2000], result.verified, result.verification
        step.status = "done" if result.ok else "failed"
        step.finished = time.time()
        self._changed(task)
