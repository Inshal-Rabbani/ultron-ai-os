"""2.14 process control, network status and longer tasks. Nothing is killed: end_processes is faked except for the
protected-name refusal, which never touches a process."""
import pytest

from jarvis.computer import system_control as S
from jarvis.core.tools import execute_tool
from jarvis.security.permissions import Risk


def run(jarvis, tool, **args):
    return execute_tool(jarvis.services, tool, args, "computer", None)


def test_list_processes_reads_the_real_list(jarvis):
    r = run(jarvis, "list_processes", sort="memory", limit=5)
    assert r.ok and len(r.data["processes"]) == 5 and "MB RAM" in r.output
    assert r.data["processes"][0]["mem_mb"] >= r.data["processes"][-1]["mem_mb"]


def test_end_process_refuses_windows_and_jarvis(jarvis):
    for name in ("lsass", "csrss.exe", "svchost", "JARVIS.exe", "winlogon"):
        assert S.end_processes(name) == (0, [(name.lower() if name.lower().endswith(".exe") else name.lower() + ".exe")])
    r = run(jarvis, "end_process", name="lsass")
    assert not r.ok and "Refused" in r.output


def test_end_process_asks_first_and_reports(jarvis, monkeypatch):
    assert jarvis.services.tools.get("end_process").risk_for({"name": "chrome"}) == Risk.DESTRUCTIVE
    monkeypatch.setattr(S, "end_processes", lambda n: (3, []))
    r = run(jarvis, "end_process", name="chrome")
    assert r.ok and r.verified and "Ended 3" in r.output and len(jarvis.approvals["seen"]) == 1
    monkeypatch.setattr(S, "end_processes", lambda n: (0, []))
    assert "No running process" in run(jarvis, "end_process", name="nothing-here").output


def test_network_status(jarvis, monkeypatch):
    monkeypatch.setattr(S, "network_info", lambda: {"wifi": "Home", "signal": "88%", "ip": "192.168.1.5",
                                                    "internet": True, "ping_ms": 21})
    r = run(jarvis, "network_status")
    assert r.ok and "Home (88%)" in r.output and "online, 21 ms" in r.output


def test_tasks_can_take_more_steps(jarvis):
    from jarvis.core.config import DEFAULTS

    assert DEFAULTS["llm"]["max_tool_iterations"] == 30


@pytest.mark.parametrize("said, tool", [
    ("what's using my ram", "list_processes"), ("what is eating my cpu", "list_processes"),
    ("task manager", "list_processes"), ("is the internet working?", "network_status"),
    ("check my wifi", "network_status"), ("am i online", "network_status"),
])
def test_quick_commands(jarvis, said, tool):
    from jarvis.core import commands

    r = commands.safe_match(jarvis.orchestrator, said)
    assert r and r.task.steps[0].tool == tool
