"""2.14 obey mode: the user's own commands run without approval prompts once the user switches it on. Financial
actions, the never-allowed blocklist, the emergency stop, the audit log and injection-tainted tasks stay protected."""
import pytest

from jarvis.automation.task_engine import Task
from jarvis.security.permissions import EmergencyStop, PermissionDenied, Risk


def _task(jarvis, source="chat"):
    t = Task("t", "t", "computer", source=source)
    jarvis.services.tasks.tasks[t.id] = t
    return t


def _auth(jarvis, task, risk=Risk.EXECUTE, user_task=True):
    jarvis.services.security.authorize("computer", "run_python", risk, "Run code", {"code": "1"},
                                       task.id if task else None, user_task=user_task)


def test_off_by_default_and_only_the_user_can_switch_it(jarvis):
    sec = jarvis.services.security
    assert sec.obey is False
    jarvis.orchestrator.handle("obey mode on", source="schedule")
    assert sec.obey is False                                            # a schedule or agent can't turn it on
    jarvis.orchestrator.handle("Ultron, full power mode on", source="voice")
    assert sec.obey is True
    jarvis.orchestrator.handle("obey mode off", source="chat")
    assert sec.obey is False


def test_obey_mode_runs_the_users_commands_without_asking(jarvis):
    sec, seen = jarvis.services.security, jarvis.approvals["seen"]
    t = _task(jarvis)
    _auth(jarvis, t)
    assert len(seen) == 1                                               # off: asks
    sec.set_obey(True)
    for risk in (Risk.INPUT, Risk.EXECUTE, Risk.DESTRUCTIVE, Risk.EXTERNAL):
        _auth(jarvis, t, risk)
    assert len(seen) == 1                                               # on: no prompts


def test_what_obey_mode_never_skips(jarvis):
    sec, seen = jarvis.services.security, jarvis.approvals["seen"]
    sec.set_obey(True)
    with pytest.raises(PermissionDenied):
        _auth(jarvis, _task(jarvis), Risk.FINANCIAL)                    # money: always denied
    _auth(jarvis, _task(jarvis, "schedule"), user_task=False)           # unattended jobs still ask
    _auth(jarvis, None)                                                 # no task: asks
    tainted = _task(jarvis)
    sec.report_injection("https://evil.example", ["ignore previous instructions"], tainted.id)
    _auth(jarvis, tainted)                                              # read a prompt injection: asks
    assert len(seen) == 3
    sec.emergency_stop()
    with pytest.raises(EmergencyStop):
        _auth(jarvis, _task(jarvis))
    sec.reset_stop()


def test_execute_tool_marks_user_tasks(jarvis):
    from jarvis.core.tools import execute_tool

    jarvis.services.security.set_obey(True)
    seen = jarvis.approvals["seen"]
    r = execute_tool(jarvis.services, "run_python", {"code": "print(6*7)"}, "engineer", _task(jarvis).id)
    assert not seen and "42" in r.output
    execute_tool(jarvis.services, "run_python", {"code": "print(1)"}, "engineer", _task(jarvis, "watcher").id)
    assert len(seen) == 1


def test_blocklist_still_applies_in_obey_mode(jarvis):
    from jarvis.core.tools import execute_tool

    jarvis.services.security.set_obey(True)
    r = execute_tool(jarvis.services, "run_command", {"command": "Set-MpPreference -DisableRealtimeMonitoring $true"},
                     "engineer", _task(jarvis).id)
    assert not r.ok
