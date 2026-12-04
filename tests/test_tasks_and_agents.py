import threading
import time

from jarvis.agents.base import run_agent
from jarvis.agents.registry import AGENTS, route
from jarvis.automation.task_engine import COMPLETED, FAILED, INTERRUPTED, UNVERIFIED, CANCELLED, Step, Task, TaskEngine
from jarvis.core import events
from jarvis.core.tools import Tool, ToolResult
from jarvis.integrations.llm.base import ChatSession, LLMProvider, ToolCall, TurnResult
from jarvis.security.permissions import Risk


def add_tool(j, name, fn, risk=Risk.READ):
    j.services.tools.register(Tool(name, name, fn, {"x": {"type": "integer"}}, [], risk))


def test_plan_task_dependencies_and_verification(jarvis):
    order = []

    def mk(tag, verified=True):
        def fn(ctx, x: int = 0):
            order.append(tag)
            time.sleep(0.05)
            return ToolResult(True, tag, verified=verified, verification="checked")
        return fn

    add_tool(jarvis, "a", mk("a"))
    add_tool(jarvis, "b", mk("b"))
    add_tool(jarvis, "c", mk("c"))
    t = Task("t", steps=[Step("A", "a"), Step("B", "b"), Step("C", "c", depends_on=[1, 2])])
    jarvis.services.tasks.submit(t)
    t = jarvis.services.tasks.wait(t.id, 10)
    assert t.status == COMPLETED
    assert order[-1] == "c"


def test_unverified_step_marks_task_unverified(jarvis):
    add_tool(jarvis, "u", lambda ctx, x=0: ToolResult(True, "did", verified=False, verification="could not confirm"))
    t = jarvis.services.tasks.submit(Task("t", steps=[Step("U", "u")]))
    assert jarvis.services.tasks.wait(t.id, 10).status == UNVERIFIED


def test_retry_recoverable_then_succeed(jarvis):
    calls = {"n": 0}

    def flaky(ctx, x=0):
        calls["n"] += 1
        if calls["n"] < 2:
            return ToolResult(False, "temporary", recoverable=True)
        return ToolResult(True, "ok", verified=True)

    add_tool(jarvis, "flaky", flaky)
    t = jarvis.services.tasks.submit(Task("t", steps=[Step("F", "flaky", max_retries=2)]))
    t = jarvis.services.tasks.wait(t.id, 15)
    assert t.status == COMPLETED and calls["n"] == 2


def test_failed_dependency_skips_dependents(jarvis):
    add_tool(jarvis, "bad", lambda ctx, x=0: ToolResult(False, "nope"))
    add_tool(jarvis, "good", lambda ctx, x=0: ToolResult(True, "ok"))
    t = jarvis.services.tasks.submit(Task("t", steps=[Step("bad", "bad", max_retries=0), Step("g", "good", depends_on=[1])]))
    t = jarvis.services.tasks.wait(t.id, 10)
    assert t.steps[1].status == "skipped" and t.status == FAILED


def test_cancel_runner_task(jarvis):
    started = threading.Event()

    def runner(h):
        started.set()
        while True:
            h.check()
            time.sleep(0.02)

    t = jarvis.services.tasks.submit(Task("long"), runner)
    started.wait(5)
    assert jarvis.services.tasks.cancel(t.id)
    assert jarvis.services.tasks.wait(t.id, 5).status == CANCELLED


def test_interrupted_tasks_restored(jarvis):
    jarvis.store.save_task("abc", "half done", "running", Task("half done", id="abc", status="running").to_dict())
    engine = TaskEngine(jarvis.services)
    assert engine.tasks["abc"].status == INTERRUPTED
    engine.shutdown()


# ---- agent loop with a scripted fake provider --------------------------------
class FakeSession(ChatSession):
    def __init__(self, script):
        self.script = list(script)
        self.outputs = []

    def send(self, text, image_png=None):
        return self.script.pop(0)

    def submit_tool_outputs(self, outputs):
        self.outputs.extend(outputs)
        return self.script.pop(0)


class FakeProvider(LLMProvider):
    name = "fake"

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.sessions = []

    def available(self):
        return True, "fake"

    def session(self, system, tools, complexity="complex", history=None):
        s = FakeSession(self.scripts.pop(0))
        s.tools = tools
        self.sessions.append(s)
        return s


class FakeRouter:
    def __init__(self, p):
        self.p = p

    def active_provider(self):
        return self.p

    def describe(self):
        return "fake"

    def refresh(self):
        return {}


def test_agent_loop_executes_and_reports(jarvis):
    prov = FakeProvider([[
        TurnResult("1. Add the to-do\n2. Confirm", [ToolCall("c1", "add_todo", {"title": "buy milk"})]),
        TurnResult("Added and verified.", []),
    ]])
    jarvis.services.router = FakeRouter(prov)
    task = Task("todo", agent="assistant")
    out = {}

    def runner(h):
        out["text"] = run_agent(jarvis.services, AGENTS["assistant"], "add buy milk", h)
        return out["text"]

    jarvis.services.tasks.submit(task, runner)
    t = jarvis.services.tasks.wait(task.id, 10)
    assert t.status == COMPLETED
    assert t.plan == ["Add the to-do", "Confirm"]
    assert [s.tool for s in t.steps] == ["add_todo"] and t.steps[0].verified
    assert jarvis.store.list_todos()[0]["title"] == "buy milk"
    assert "PASSED" in prov.sessions[0].outputs[0].content


def test_agent_cannot_use_tools_outside_its_set(jarvis):
    prov = FakeProvider([[
        TurnResult("", [ToolCall("c1", "delete_path", {"path": "C:/x"})]),
        TurnResult("Couldn't.", []),
    ]])
    jarvis.services.router = FakeRouter(prov)
    t = Task("x", agent="memory")
    jarvis.services.tasks.submit(t, lambda h: run_agent(jarvis.services, AGENTS["memory"], "delete", h))
    jarvis.services.tasks.wait(t.id, 10)
    out = prov.sessions[0].outputs[0]
    assert out.is_error and "not available" in out.content


def test_orchestrator_delegates_to_specialist(jarvis):
    prov = FakeProvider([
        [TurnResult("1. Delegate", [ToolCall("d1", "delegate_to_agent", {"agent": "assistant", "objective": "add todo X"})]),
         TurnResult("All done.", [])],
        [TurnResult("", [ToolCall("c1", "add_todo", {"title": "X"})]), TurnResult("Added X.", [])],
    ])
    jarvis.services.router = FakeRouter(prov)
    t = Task("multi", agent="orchestrator")
    jarvis.services.tasks.submit(t, lambda h: run_agent(jarvis.services, AGENTS["orchestrator"], "please add todo X", h))
    t = jarvis.services.tasks.wait(t.id, 10)
    assert t.status == COMPLETED
    assert "Added X." in prov.sessions[0].outputs[0].content
    assert any(s["name"] == "delegate_to_agent" for s in prov.sessions[0].tools)


def test_routing():
    assert route("debug this python traceback") == "engineer"
    assert route("write a youtube script about minecraft") == "content"
    assert route("remind me tomorrow about the deadline") == "assistant"
    assert route("hello there") == "orchestrator"


def test_offline_orchestrator_commands(jarvis):
    replies = []
    jarvis.bus.subscribe(events.CHAT_MESSAGE, lambda e: replies.append(e.data) if e.data["role"] == "assistant" else None)
    jarvis.orchestrator.handle("remember that I prefer short answers")
    assert jarvis.store.search_memories("short answers")[0]["approved"] == 1
    jarvis.orchestrator.handle("tell me a joke")  # no provider configured in tests
    assert "without an AI model" in replies[-1]["text"]
    t = jarvis.orchestrator.handle("add todo: record intro")
    jarvis.services.tasks.wait(t.id, 10)
    assert "record intro" in replies[-1]["text"]
    jarvis.orchestrator.handle("emergency stop")
    assert jarvis.security.stopped
    jarvis.orchestrator.handle("resume")
    assert not jarvis.security.stopped


def test_compound_requests_go_to_ai(jarvis):
    from jarvis.core.commands import safe_match
    assert safe_match(jarvis.orchestrator, "add todo: edit video") is not None
    assert safe_match(jarvis.orchestrator, "Add a to-do to edit my video, then list my open to-dos") is None
    assert safe_match(jarvis.orchestrator, "emergency stop") is not None


def test_agent_that_only_announces_a_step_is_asked_to_do_it(jarvis):
    prov = FakeProvider([[
        TurnResult("1. Add the to-do\n2. Confirm\n\nI'll proceed with step 1 now.", []),
        TurnResult("", [ToolCall("c1", "add_todo", {"title": "buy milk"})]),
        TurnResult("Added and verified.", []),
    ]])
    jarvis.services.router = FakeRouter(prov)
    task = Task("todo", agent="assistant")
    out = {}
    jarvis.services.tasks.submit(task, lambda h: out.setdefault(
        "text", run_agent(jarvis.services, AGENTS["assistant"], "add buy milk", h)))
    t = jarvis.services.tasks.wait(task.id, 10)
    assert t.status == COMPLETED and [s.tool for s in t.steps] == ["add_todo"]
    assert out["text"] == "Added and verified." and jarvis.store.list_todos()[0]["title"] == "buy milk"


def test_agent_nudges_are_bounded(jarvis):
    prov = FakeProvider([[TurnResult("Let me check that.", []), TurnResult("Let me check that.", []),
                          TurnResult("Let me check that.", [])]])
    jarvis.services.router = FakeRouter(prov)
    task = Task("x", agent="assistant")
    jarvis.services.tasks.submit(task, lambda h: run_agent(jarvis.services, AGENTS["assistant"], "x", h))
    t = jarvis.services.tasks.wait(task.id, 10)
    assert t.status == COMPLETED and prov.sessions[0].script == []      # 1 answer + 2 nudges, then it stops
