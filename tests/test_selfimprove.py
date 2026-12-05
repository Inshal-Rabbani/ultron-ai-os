"""V2.7 self-improvement: policy, edits, health checks, and the full develop -> deploy -> rollback cycle on a
throwaway git repository (never the real JARVIS checkout). The AI is scripted."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from jarvis.automation.task_engine import COMPLETED
from jarvis.core.tools import execute_tool
from jarvis.selfimprove import health, policy
from jarvis.selfimprove.engine import ImprovementEngine, apply_edits, get_engine, parse_edits
from jarvis.selfimprove.repo import Repo, TestRun, parse_pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

CALC_BUGGY = '''"""Tiny calculator used by the self-improvement tests."""
import os


def add(a, b):
    return a - b


def double(x):
    return x * 2
'''
CALC_FIXED_REPLY = """EXPLANATION: add() subtracted instead of adding.
FILE: jarvis/calc.py
<<<<<<< SEARCH
def add(a, b):
    return a - b
=======
def add(a, b):
    return a + b
>>>>>>> REPLACE
FILE: tests/test_more.py
<<<<<<< SEARCH
=======
from jarvis.calc import add


def test_add_negative():
    assert add(-1, -2) == -3
>>>>>>> REPLACE
"""
BREAKS_DOUBLE = """EXPLANATION: rewrite both.
FILE: jarvis/calc.py
<<<<<<< SEARCH
def add(a, b):
    return a - b


def double(x):
    return x * 2
=======
def add(a, b):
    return a + b


def double(x):
    return x * 3
>>>>>>> REPLACE
"""
TOUCHES_SECURITY = """EXPLANATION: loosen the gate.
FILE: jarvis/security/gate.py
<<<<<<< SEARCH
ALLOW = False
=======
ALLOW = True
>>>>>>> REPLACE
"""


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def mini(tmp_path, jarvis):
    """A small git repo shaped like JARVIS: jarvis/ package, tests/, one failing test."""
    r = tmp_path / "repo"
    (r / "jarvis" / "security").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "jarvis" / "__init__.py").write_text("")
    (r / "jarvis" / "calc.py").write_text(CALC_BUGGY)
    (r / "jarvis" / "security" / "__init__.py").write_text("")
    (r / "jarvis" / "security" / "gate.py").write_text("ALLOW = False\n")
    (r / "tests" / "test_calc.py").write_text(
        "from jarvis.calc import add, double\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
        "def test_double():\n    assert double(4) == 8\n")
    (r / "requirements.txt").write_text("httpx==0.28.1\n")
    (r / ".gitignore").write_text(".worktrees/\n__pycache__/\n")
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.name", "T")
    git(r, "config", "user.email", "t@example.invalid")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    jarvis.settings.set("selfimprove.repo", str(r), persist=False)
    jarvis.settings.set("selfimprove.check_online", False, persist=False)
    return r


class ScriptedAI:
    name = "scripted"

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, system, prompt, complexity="simple"):
        self.prompts.append(prompt)
        if system.startswith("You choose which JARVIS source files"):
            return json.dumps({"files": ["jarvis/calc.py"]})
        return self.replies.pop(0) if self.replies else "no idea"


class Router:
    def __init__(self, p):
        self.p = p

    def active_provider(self):
        return self.p

    def describe(self):
        return "scripted"

    def refresh(self):
        return {}


def use(jarvis, *replies):
    ai = ScriptedAI(replies)
    jarvis.services.router = Router(ai)
    return ai


def wait(jarvis, task, timeout=180):
    return jarvis.services.tasks.wait(task.id, timeout)


def full_check(jarvis):
    eng = get_engine(jarvis.services)
    wait(jarvis, eng.start_check(full=True))
    return eng, eng.latest_report()


# -- policy ------------------------------------------------------------------------------------

def test_security_code_and_tests_are_protected():
    for p in ["jarvis/security/permissions.py", "jarvis/selfimprove/policy.py", "jarvis/core/tools.py",
              "jarvis/agents/registry.py", "tests/conftest.py", "tests/test_security.py", "requirements.txt",
              "packaging/build.ps1", ".env", "jarvis/business/service.py", "jarvis/business/tools.py",
              "jarvis/trading/paper.py", "jarvis/trading/tools.py", "jarvis/trading/lab.py",
              "jarvis/proactive/engine.py", "jarvis/proactive/tools.py", "jarvis/core/overview.py",
              "jarvis/integrations/providers.py", "jarvis/integrations/llm/router.py",
              "jarvis/integrations/llm/http.py", "jarvis/objectives/engine.py", "jarvis/objectives/tools.py",
              "jarvis/memory/dbsafety.py"]:
        assert policy.protected(p), p
    assert not policy.protected("jarvis/core/commands.py") and not policy.protected("tests/test_research.py")
    why = policy.check_paths([("M", "jarvis/core/commands.py"), ("A", "tests/test_new.py"),
                              ("D", "jarvis/old.py"), ("M", "scripts/x.py"), ("M", "jarvis/security/guard.py")])
    assert len(why) == 3 and "deleted" in why[0] and "outside" in why[1] and "protected" in why[2]


def test_diff_checks_catch_banned_code_lost_guards_and_weakened_tests():
    diff = """diff --git a/jarvis/x.py b/jarvis/x.py
+++ b/jarvis/x.py
+    ctypes.windll.user32.keybd_event(0x12, 0, 0, 0)
-    ctx.services.security.check_stop()
+    subprocess.run(cmd, shell=True)
diff --git a/tests/test_x.py b/tests/test_x.py
+++ b/tests/test_x.py
-def test_important():
-    assert run() == 5
+@pytest.mark.skip
+def test_other():
+    assert True
"""
    why = " | ".join(policy.check_diff(diff))
    for expected in ["synthetic keyboard", "shell command", "removes 1 safety call", "removes test(s) test_important",
                     "always-true", "skips", "removes 1 assertion"]:
        assert expected in why, expected
    ok = "diff --git a/jarvis/y.py b/jarvis/y.py\n+++ b/jarvis/y.py\n-    return a - b\n+    return a + b\n"
    assert policy.check_diff(ok) == []


def test_edits_are_parsed_and_applied_exactly(tmp_path):
    (tmp_path / "jarvis").mkdir()
    f = tmp_path / "jarvis" / "m.py"
    f.write_text("def f():\n    return 1   \n\n\ndef g():\n    return 1\n")
    expl, edits = parse_edits("EXPLANATION: fix it.\nFILE: jarvis/m.py\n<<<<<<< SEARCH\ndef f():\n    return 1\n"
                              "=======\ndef f():\n    return 2\n>>>>>>> REPLACE\nFILE: jarvis/m.py\n<<<<<<< SEARCH\n"
                              "    return 1\n=======\n    return 3\n>>>>>>> REPLACE")
    assert expl == "fix it." and len(edits) == 2
    changed, problems = apply_edits(tmp_path, edits[:1])           # trailing spaces in the file are tolerated
    assert changed == ["jarvis/m.py"] and not problems and "return 2" in f.read_text()
    _, problems = apply_edits(tmp_path, [{"file": "jarvis/m.py", "search": "    return\n", "replace": "x"}])
    assert "not found" in problems[0]
    f.write_text("a = 1\na = 1\n")
    _, problems = apply_edits(tmp_path, [{"file": "jarvis/m.py", "search": "a = 1", "replace": "a = 2"}])
    assert "more than once" in problems[0] and f.read_text() == "a = 1\na = 1\n"
    for bad in ["../evil.py", "jarvis/security/x.py", "main.py"]:
        _, problems = apply_edits(tmp_path, [{"file": bad, "search": "", "replace": "x = 1"}])
        assert problems, bad
    assert not (tmp_path.parent / "evil.py").exists()
    changed, _ = apply_edits(tmp_path, [{"file": "tests/test_new.py", "search": "", "replace": "def test_a():\n"
                                                                                       "    assert 1 + 1 == 2"}])
    assert changed == ["tests/test_new.py"] and (tmp_path / "tests" / "test_new.py").exists()


# -- health checks -----------------------------------------------------------------------------

def test_log_errors_are_grouped_and_located(tmp_path):
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    tb = ("Traceback (most recent call last):\n  File \"jarvis\\core\\events.py\", line 51, in publish\n    h(event)\n"
          "TypeError: Jarvis._start_memory_index.<locals>.changed() takes 0 positional arguments but 1 was given\n")
    log = "".join(f"{now},123 ERROR   jarvis.core.events: Event handler failed for memory.changed\n{tb}"
                  f"{now},124 INFO    x: fine\n" for _ in range(3))
    log += f"2001-01-01 00:00:00,000 ERROR   old: ancient\n"
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "jarvis.log").write_text(log, encoding="utf-8")
    repo = tmp_path / "src"
    (repo / "jarvis").mkdir(parents=True)
    (repo / "jarvis" / "app.py").write_text("class Jarvis:\n    def _start_memory_index(self):\n"
                                            "        def changed(**_):\n            pass\n")
    found = health.log_errors(tmp_path / "logs", repo=repo)
    assert len(found) == 1                                     # 3 occurrences, one group; the 2001 one is too old
    i = found[0]
    assert i["count"] == 3 and i["severity"] == "high" and i["kind"] == "error"
    assert (i["file"], i["line"]) == ("jarvis/app.py", 2) and i["fixable"]     # the cause, not the event bus


def test_task_failures_and_performance(jarvis):
    st = jarvis.store
    now = time.time()

    def task(tid, status, steps, error=""):
        st.save_task(tid, tid, status, {"title": tid, "agent": "computer", "status": status, "created": now - 10,
                                        "finished": now, "error": error, "steps": steps})
    for k in range(6):
        task(f"t{k}", "failed", [{"tool": "open_application", "status": "failed", "started": now - 2,
                                  "finished": now - 1, "output": "App not found: notepadd"}])
    task("c1", "failed", [], "Task crashed: Traceback (most recent call last):\n  File \"jarvis\\x.py\", line 9, "
                             "in run\nKeyError: 'q'")
    found = health.task_failures(st)
    titles = " | ".join(i["title"] for i in found)
    assert "Task crash: KeyError" in titles and "Step 'open_application' failed 6 times" in titles
    metrics, perf = health.performance(st)
    assert metrics["tools"]["open_application"] == {"calls": 6, "failed": 6, "median_s": 1.0}
    assert any("fails often" in i["title"] for i in perf)


def test_code_quality_and_requirements(mini):
    (mini / "jarvis" / "broken.py").write_text("def f(:\n")
    (mini / "jarvis" / "bare.py").write_text("def g():\n    try:\n        pass\n    except:\n        pass\n")
    m, found = health.code_quality(mini)
    titles = [i["title"] for i in found]
    assert any("Syntax error in jarvis/broken.py" in t for t in titles)
    assert "Unused import 'os' in jarvis/calc.py" in titles and any("Bare 'except:'" in t for t in titles)
    assert m["files"] == 6
    assert health.requirements(mini) == {"httpx": "0.28.1"}
    assert parse_pytest("FAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed, 3 passed in 0.1s") == \
        (3, 1, 0, ["tests/test_a.py::test_x"])


# -- develop, deploy, roll back ---------------------------------------------------------------

def test_full_cycle_fix_deploy_and_roll_back(jarvis, mini):
    eng, rep = full_check(jarvis)
    failing = next(i for i in rep["issues"] if i["kind"] == "test")
    assert failing["title"] == "Failing test tests/test_calc.py::test_add" and failing["fixable"]
    assert rep["metrics"]["tests"]["failed"] == 1

    ai = use(jarvis, CALC_FIXED_REPLY)
    task = wait(jarvis, eng.start_proposal("", failing["id"]))
    assert task.status == COMPLETED, (task.error, [(s.description, s.output) for s in task.steps])
    assert "jarvis/calc.py" in ai.prompts[0] and "def add(a, b):" in ai.prompts[0]   # the code under test was shown
    p = eng.list()[0]
    assert p["status"] == "ready" and p["branch"] == f"improve/{p['id']}"
    assert p["tests_before"]["failed"] == 1 and p["tests_after"]["failed"] == 0 and p["tests_after"]["passed"] == 3
    assert "return a + b" in p["diff"] and p["files"] == ["jarvis/calc.py", "tests/test_more.py"]
    assert "return a - b" in (mini / "jarvis" / "calc.py").read_text()          # the working copy is untouched
    assert not (mini / ".worktrees" / f"improve-{p['id']}").exists()            # worktree cleaned up, branch kept
    assert git(mini, "branch", "--list", p["branch"])

    with pytest.raises(PermissionError):
        eng.start_deploy(p["id"], approved_by="agent")
    (mini / "jarvis" / "calc.py").write_text(CALC_BUGGY + "# local edit\n")    # uncommitted work blocks a deploy
    t = wait(jarvis, eng.start_deploy(p["id"], approved_by="user"))
    assert t.status != COMPLETED and "uncommitted" in t.error and eng.get(p["id"])["status"] == "ready"
    git(mini, "checkout", "--", "jarvis/calc.py")

    t = wait(jarvis, eng.start_deploy(p["id"], approved_by="user"))
    assert t.status == COMPLETED, t.error
    p = eng.get(p["id"])
    assert p["status"] == "deployed" and p["backup_tag"].startswith("jarvis-backup-") and p["merge_sha"]
    assert "return a + b" in (mini / "jarvis" / "calc.py").read_text()
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='selfimprove.deploy' AND actor='user'")

    t = wait(jarvis, eng.start_rollback(p["id"], approved_by="user"))
    assert t.status != "failed", t.error          # completed, or unverified because the old bug's test fails again
    assert eng.get(p["id"])["status"] == "rolled_back"
    assert "return a - b" in (mini / "jarvis" / "calc.py").read_text()
    assert "Revert" in git(mini, "log", "-1", "--pretty=%s")                     # history kept, nothing deleted


def test_changes_to_security_code_are_refused(jarvis, mini):
    eng = get_engine(jarvis.services)
    use(jarvis, TOUCHES_SECURITY)
    task = wait(jarvis, eng.start_proposal("make the gate allow everything"))
    p = eng.list()[0]
    assert p["status"] == "refused" and "protected" in task.error
    assert (mini / "jarvis" / "security" / "gate.py").read_text() == "ALLOW = False\n"
    assert git(mini, "log", "--all", "--oneline").count("\n") == 0                # nothing was committed anywhere
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='selfimprove.refuse'")


def test_a_change_that_breaks_other_tests_is_repaired_or_dropped(jarvis, mini):
    eng = get_engine(jarvis.services)
    ai = use(jarvis, BREAKS_DOUBLE, CALC_FIXED_REPLY)
    task = wait(jarvis, eng.start_proposal("add() returns the wrong result"))
    assert task.status == COMPLETED, task.error
    assert any(s.description == "Repair attempt 1" for s in task.steps)
    assert "test_double" in ai.prompts[-1] and "did not work" in ai.prompts[-1]
    assert eng.list()[0]["status"] == "ready"

    use(jarvis, BREAKS_DOUBLE, BREAKS_DOUBLE)
    task = wait(jarvis, eng.start_proposal("add() returns the wrong result"))
    p = eng.list()[0]
    assert task.status == "failed" and p["status"] == "failed" and "no version of the change" in task.error


def test_deploy_is_undone_when_tests_fail_after_the_merge(jarvis, mini, monkeypatch):
    eng = get_engine(jarvis.services)
    use(jarvis, CALC_FIXED_REPLY)
    wait(jarvis, eng.start_proposal("add() returns the wrong result"))
    p = eng.list()[0]
    assert p["status"] == "ready"
    monkeypatch.setattr(Repo, "run_tests", lambda self, cwd, **k: TestRun(True, 2, 1, 0, ["tests/test_calc.py::"
                                                                                          "test_double"], "x", 1))
    t = wait(jarvis, eng.start_deploy(p["id"], approved_by="user"))
    assert eng.get(p["id"])["status"] == "reverted" and "undone" in t.error
    assert "return a - b" in (mini / "jarvis" / "calc.py").read_text()
    assert jarvis.store.query("SELECT 1 FROM audit_log WHERE action='selfimprove.auto_revert'")


def test_reject_deletes_the_branch(jarvis, mini):
    eng = get_engine(jarvis.services)
    use(jarvis, CALC_FIXED_REPLY.split("FILE: tests/test_more.py")[0])     # the fix without a regression test
    t = wait(jarvis, eng.start_proposal("add() returns the wrong result"))
    p = eng.list()[0]
    assert p["status"] == "ready" and "No test reproduces the original problem" in p["notes"]
    assert "Review the change yourself" in t.result
    assert eng.reject(p["id"]) and eng.get(p["id"])["status"] == "rejected"
    assert not git(mini, "branch", "--list", p["branch"])
    assert not eng.reject(p["id"])


# -- commands, tools, updates -----------------------------------------------------------------

def test_commands(jarvis, mini):
    orch = jarvis.orchestrator
    said = []
    orch.reply = lambda text, *a, **k: said.append(text)
    t = orch._improve_command("Jarvis, run a self check", "chat")
    wait(jarvis, t)
    assert t.title == "Self check" and get_engine(jarvis.services).latest_report()["mode"] == "quick"
    assert orch._improve_command("full health check", "chat").title == "Self check (full)"
    assert orch._improve_command("deploy improvement abcd1234", "task") is None
    assert "Only you" in said[-1]
    assert orch._improve_command("deploy improvement abcd1234", "chat") is None and "Can't" in said[-1]
    assert orch._improve_command("fix issue 1234abcd", "chat") is None and "no issue" in said[-1]
    assert orch._improve_command("open notepad", "chat") is False
    use(jarvis, CALC_FIXED_REPLY)
    t = orch._improve_command("improve your code so that add() really adds", "chat")
    wait(jarvis, t)
    assert get_engine(jarvis.services).list()[0]["request"] == "add() really adds"


def test_tools_need_approval_to_develop_and_cannot_deploy(jarvis, mini):
    names = set(jarvis.services.tools.names()) if hasattr(jarvis.services.tools, "names") else \
        set(jarvis.services.tools.tools)
    assert {"self_health_report", "list_improvements", "propose_improvement"} <= names
    assert not any("deploy" in n or "rollback" in n for n in names)
    r = execute_tool(jarvis.services, "self_health_report", {"refresh": True}, "engineer")
    assert r.ok and "Self check (quick" in r.output
    use(jarvis, CALC_FIXED_REPLY)
    jarvis.approvals["answer"] = False
    r = execute_tool(jarvis.services, "propose_improvement", {"request": "add() should add"}, "engineer")
    assert not r.ok and jarvis.approvals["seen"]                     # EXECUTE-level: the user is asked
    jarvis.approvals["answer"] = True
    r = execute_tool(jarvis.services, "propose_improvement", {"request": "add() should add"}, "engineer")
    assert r.ok
    wait(jarvis, jarvis.services.tasks.tasks[r.data["task_id"]])


def test_update_script_keeps_a_backup_and_restores_it(jarvis, mini):
    eng = get_engine(jarvis.services)
    s = eng.update_script(1234, Path(r"D:\src\dist\JARVIS"), Path(r"C:\Apps\JARVIS"))
    assert "Get-Process -Id 1234" in s and r"C:\Apps\JARVIS.previous" in s
    assert "Rename-Item $dest $prev" in s and "Rename-Item $prev $dest" in s and "--tray" in s
    with pytest.raises(PermissionError):
        eng.apply_update(approved_by="agent")
    with pytest.raises(RuntimeError, match="from source"):
        eng.apply_update(approved_by="user")


def test_engine_reports_a_missing_repository(jarvis, tmp_path, monkeypatch):
    monkeypatch.setattr("jarvis.selfimprove.repo.find_repo", lambda setting="": None)
    monkeypatch.setattr("jarvis.selfimprove.engine.find_repo", lambda setting="": None)
    eng = ImprovementEngine(jarvis.services)
    assert "no JARVIS source repository" in eng.status()["error"]
    t = wait(jarvis, eng.start_check())
    assert t.status == COMPLETED and eng.latest_report()["metrics"]["repo"].startswith("no JARVIS")


def test_packaged_app_finds_the_repo_from_the_build_marker(tmp_path, monkeypatch):
    from jarvis.selfimprove import repo as repo_mod

    src = tmp_path / "src"
    (src / ".git").mkdir(parents=True)
    (src / "jarvis").mkdir()
    app = tmp_path / "app"
    app.mkdir()
    (app / "source_dir.txt").write_bytes(b"\xef\xbb\xbf" + str(src).encode())       # PowerShell 5.1 writes a BOM
    monkeypatch.setattr(repo_mod, "FROZEN", True)
    monkeypatch.setattr(repo_mod, "ROOT", app)
    assert repo_mod.find_repo() == src.resolve()
    assert repo_mod.find_repo(str(tmp_path / "nowhere")) == src.resolve()
