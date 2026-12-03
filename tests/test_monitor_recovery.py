"""Milestone 9: monitoring, watchers, self-healing, agent recovery and provider failover."""
import subprocess
import sys
import time

from jarvis.agents.base import recovery_hint, run_agent
from jarvis.agents.registry import AGENTS
from jarvis.automation.monitor import Monitor
from jarvis.automation.task_engine import COMPLETED, FAILED, Task
from jarvis.core import events, system_info
from jarvis.core.tools import Tool, ToolResult, execute_tool
from jarvis.integrations.llm.base import ChatSession, LLMError, LLMProvider, ToolCall, TurnResult
from jarvis.security.permissions import Risk


def snap(cpu=10.0, ram=4.0, battery=None, plugged=None, gpu_temp=None):
    return system_info.SystemStatus(cpu=cpu, ram_used_gb=ram, ram_total_gb=16.0, battery=battery, plugged=plugged,
                                    gpu_temp=gpu_temp, gpu_name="gpu" if gpu_temp else None,
                                    vram_used_gb=1.0 if gpu_temp else None, vram_total_gb=8.0 if gpu_temp else None,
                                    gpu_util=5.0 if gpu_temp else None)


def collect(jarvis, topic):
    got = []
    jarvis.bus.subscribe(topic, lambda e: got.append(e.data))
    return got


def test_sustained_cpu_alert_with_cooldown(jarvis):
    readings = {"s": snap(cpu=97)}
    m = Monitor(jarvis.services, snapshot_fn=lambda: readings["s"])
    alerts = collect(jarvis, events.MONITOR_ALERT)
    t0 = 1_000_000.0
    m.check_system(t0)
    m.check_system(t0 + 30)
    assert not alerts  # not sustained long enough yet
    m.check_system(t0 + 61)
    assert len(alerts) == 1 and "CPU" in alerts[0]["text"]
    m.check_system(t0 + 120)
    assert len(alerts) == 1  # cooldown
    readings["s"] = snap(cpu=20)
    m.check_system(t0 + 130)
    assert m._sustained.get("cpu") is None


def test_low_battery_alert_immediate(jarvis):
    m = Monitor(jarvis.services, snapshot_fn=lambda: snap(battery=9, plugged=False))
    alerts = collect(jarvis, events.MONITOR_ALERT)
    checks = m.check_system(time.time())
    assert any(c.name == "Battery" and not c.ok for c in checks)
    assert alerts and "Battery" in alerts[0]["text"]
    assert jarvis.store.query("SELECT COUNT(*) n FROM alerts")[0]["n"] == 1


def test_file_ready_watcher(jarvis, workdir):
    m = Monitor(jarvis.services, snapshot_fn=snap)
    chat = collect(jarvis, events.CHAT_MESSAGE)
    target = workdir / "render.mp4"
    wid = m.add_watcher("file_ready", str(target), "Render")
    assert m.check_watchers(1) == 0  # file not there yet
    (workdir / "render.mp4.part").write_bytes(b"x")
    target.write_bytes(b"x" * 1000)
    assert m.check_watchers(2) == 0  # partial marker present
    (workdir / "render.mp4.part").unlink()
    assert m.check_watchers(3) == 0  # size first seen
    assert m.check_watchers(4) == 0  # stable 1
    assert m.check_watchers(5) == 1  # stable 2 -> fires
    assert not m.list_watchers()
    assert "Render" in chat[-1]["text"] and "ready" in chat[-1]["text"]
    assert m.list_watchers(include_done=True)[0]["id"] == wid


def test_folder_watcher_ignores_partial_downloads(jarvis, workdir):
    (workdir / "old.txt").write_text("x")
    m = Monitor(jarvis.services, snapshot_fn=snap)
    m.add_watcher("folder_new_files", str(workdir), "Downloads")
    (workdir / "movie.mkv.crdownload").write_text("partial")
    assert m.check_watchers(1) == 0
    (workdir / "movie.mkv").write_text("done!")
    assert m.check_watchers(2) == 0  # seen once, must be stable
    assert m.check_watchers(3) == 1


def test_process_exit_watcher_with_own_scratch_process(jarvis):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    m = Monitor(jarvis.services, snapshot_fn=snap)
    m.add_watcher("process_exit", str(proc.pid), "Scratch job")
    assert m.check_watchers(time.time()) == 0
    proc.wait(10)
    assert m.check_watchers(time.time()) == 1


def test_process_watcher_rejects_unknown_process(jarvis):
    r = execute_tool(jarvis.services, "watch_process", {"process": "definitely_not_running_xyz.exe"}, "assistant")
    assert not r.ok and "No running process" in r.output


def test_task_watchdog_flags_stalled_task(jarvis):
    import threading

    release = threading.Event()
    t = jarvis.services.tasks.submit(Task("slow job"), lambda h: release.wait(10) and "ok")
    time.sleep(0.2)
    m = Monitor(jarvis.services, snapshot_fn=snap)
    alerts = collect(jarvis, events.MONITOR_ALERT)
    m.check_tasks(time.time() + m.stall_s + 5)
    assert alerts and "no progress" in alerts[0]["text"]
    m.check_tasks(time.time() + m.stall_s + 50)
    assert len(alerts) == 1  # reported once per task
    release.set()
    jarvis.services.tasks.wait(t.id, 10)


def test_scheduler_self_heals(jarvis):
    sched = jarvis.services.scheduler
    sched.start()

    class Dead:
        def is_alive(self):
            return False

    sched._thread = Dead()
    m = Monitor(jarvis.services, snapshot_fn=snap)
    m.heal_services()
    assert sched._thread.is_alive()
    sched.stop()


def test_health_report_and_tool(jarvis):
    m = Monitor(jarvis.services, snapshot_fn=snap)
    jarvis.services.monitor = m
    jarvis.services.extras["monitor"] = m
    names = {c.name for c in m.health_report()}
    assert {"AI core", "Audit log integrity", "Database", "Emergency stop", "CPU"} <= names
    r = execute_tool(jarvis.services, "health_check", {}, "assistant")
    assert r.ok and "Audit log integrity" in r.output


def test_recovery_hints():
    assert "list_windows" in recovery_hint("No window matching 'Notepad'")
    assert "search_files" in recovery_hint("File not found: C:/x.txt")
    assert "inspect_window" in recovery_hint("Control 'Save' not found in 'App'. Use inspect_window.")


# ---- agent recovery & provider failover ------------------------------------
class ScriptSession(ChatSession):
    def __init__(self, script):
        self.script, self.outputs = list(script), []

    def _next(self):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, text, image_png=None):
        self.sent = text
        return self._next()

    def submit_tool_outputs(self, outputs):
        self.outputs.extend(outputs)
        return self._next()


class ScriptProvider(LLMProvider):
    def __init__(self, name, scripts):
        self.name, self.scripts, self.sessions = name, list(scripts), []

    def available(self):
        return True, self.name

    def session(self, system, tools, complexity="complex", history=None):
        s = ScriptSession(self.scripts.pop(0))
        self.sessions.append(s)
        return s


class TwoProviderRouter:
    def __init__(self, a, b):
        self.providers = {"anthropic": a, "ollama": b}

    def active_provider(self):
        return self.providers["anthropic"]

    def refresh(self):
        return self.status()

    def status(self):
        return {"anthropic": (True, ""), "ollama": (True, "")}

    def describe(self):
        return "two"


def test_repeated_identical_failure_gets_escalating_guidance(jarvis):
    jarvis.services.tools.register(Tool("flaky_find", "x", lambda ctx, name="": ToolResult(False, f"No window matching '{name}'"),
                                        {"name": {"type": "string"}}, [], Risk.READ))
    AGENTS["computer"].tools.append("flaky_find")
    try:
        call = ToolCall("c", "flaky_find", {"name": "Nope"})
        prov = ScriptProvider("anthropic", [[TurnResult("", [call]), TurnResult("", [call]), TurnResult("I can't find it.", [])]])
        jarvis.services.router = TwoProviderRouter(prov, prov)
        t = Task("find", agent="computer")
        jarvis.services.tasks.submit(t, lambda h: run_agent(jarvis.services, AGENTS["computer"], "find window", h))
        jarvis.services.tasks.wait(t.id, 10)
        outs = prov.sessions[0].outputs
        assert "list_windows" in outs[0].content and "failed twice" not in outs[0].content
        assert "failed twice" in outs[1].content
    finally:
        AGENTS["computer"].tools.remove("flaky_find")


def test_transient_llm_error_is_retried(jarvis):
    prov = ScriptProvider("anthropic", [[LLMError("rate limited", retryable=True), TurnResult("Hello!", [])]])
    jarvis.services.router = TwoProviderRouter(prov, prov)
    t = Task("hi")
    jarvis.services.tasks.submit(t, lambda h: run_agent(jarvis.services, AGENTS["orchestrator"], "hi", h))
    t = jarvis.services.tasks.wait(t.id, 15)
    assert t.status == COMPLETED and t.result == "Hello!"


def test_provider_failover_continues_task(jarvis):
    primary = ScriptProvider("anthropic", [[
        TurnResult("1. add", [ToolCall("c1", "add_todo", {"title": "export video"})]),
        LLMError("Anthropic API key was rejected", retryable=False),
    ]])
    backup = ScriptProvider("ollama", [[TurnResult("Done: to-do added earlier, verified.", [])]])
    jarvis.services.router = TwoProviderRouter(primary, backup)
    alerts = collect(jarvis, events.MONITOR_ALERT)
    replies = collect(jarvis, events.CHAT_MESSAGE)
    task = jarvis.orchestrator.handle("Put exporting the video on my to-do list and confirm it")
    t = jarvis.services.tasks.wait(task.id, 15)
    assert t.status == COMPLETED
    assert [s.tool for s in t.steps] == ["add_todo"]  # not repeated by the backup
    assert "Steps already executed" in backup.sessions[0].sent
    assert any("switched to ollama" in a["text"] for a in alerts)
    assert "Done" in replies[-1]["text"]


def test_no_failover_when_no_alternative(jarvis):
    prov = ScriptProvider("anthropic", [[LLMError("down", retryable=False)]])

    class OneRouter(TwoProviderRouter):
        def status(self):
            return {"anthropic": (True, ""), "ollama": (False, "")}

    jarvis.services.router = OneRouter(prov, ScriptProvider("ollama", []))
    task = jarvis.orchestrator.handle("hello there friend")
    assert jarvis.services.tasks.wait(task.id, 10).status == FAILED


def test_retry_task_reruns_objective(jarvis):
    prov = ScriptProvider("anthropic", [[LLMError("down", retryable=False)], [TurnResult("Worked this time.", [])]])

    class OneRouter(TwoProviderRouter):
        def status(self):
            return {"anthropic": (True, ""), "ollama": (False, "")}

    jarvis.services.router = OneRouter(prov, ScriptProvider("ollama", []))
    first = jarvis.orchestrator.handle("summarize my week please")
    assert jarvis.services.tasks.wait(first.id, 10).status == FAILED
    second = jarvis.orchestrator.retry_task(first.id)
    assert second is not None and second.id != first.id
    assert jarvis.services.tasks.wait(second.id, 10).status == COMPLETED


def test_internal_tags_stripped():
    from jarvis.core.orchestrator import strip_internal_tags
    assert strip_internal_tags("Done. [verification: PASSED - watcher stored]") == "Done."
    assert strip_internal_tags("Hmm\n[recovery] Call list_windows to see titles.") == "Hmm"


def test_process_label_comes_from_real_process(jarvis):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
    m = Monitor(jarvis.services, snapshot_fn=snap)
    jarvis.services.extras["monitor"] = m
    r = execute_tool(jarvis.services, "watch_process", {"process": proc.pid, "label": "obs64.exe"}, "assistant")
    assert r.ok
    label = m.list_watchers()[0]["label"]
    assert "python" in label.lower() and "obs64" not in label
    proc.kill()
