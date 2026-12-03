"""V2 learning engine: skill library, source ingestion, the learn -> build -> practise -> verify pipeline,
approval rules and skill execution. A scripted fake AI model drives the pipeline; the sandbox, test runner and
library are real."""
import json
import shutil

import httpx
import pytest

from jarvis.automation.task_engine import COMPLETED, FAILED
from jarvis.computer.shell import project_dir
from jarvis.core.tools import execute_tool
from jarvis.learning import sources as src
from jarvis.learning.engine import (LearningEngine, code_problems, confidence_for, parse_build, parse_pytest,
                                    weakened)
from jarvis.learning.library import SkillLibrary

GOOD_CODE = '''
def run(text: str, sep: str = ",") -> list:
    """Split one CSV-like line into trimmed fields."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return [f.strip() for f in text.split(sep)] if text else []
'''
GOOD_TESTS = '''
import pytest
from skill import run

def test_basic():
    assert run("a, b,c") == ["a", "b", "c"]

def test_sep():
    assert run("a;b", sep=";") == ["a", "b"]

def test_empty():
    assert run("") == []

def test_type():
    with pytest.raises(TypeError):
        run(5)
'''
BUGGY_CODE = GOOD_CODE.replace("f.strip()", "f")


def build_reply(code=GOOD_CODE, tests=GOOD_TESTS, name="split csv line"):
    meta = {"name": name, "description": "split a CSV line", "usage": "run(text='a,b') -> list",
            "dependencies": [], "limitations": ["no quoted fields"]}
    return f"===META===\n{json.dumps(meta)}\n===CODE===\n```python\n{code}\n```\n===TESTS===\n{tests}\n===END==="


class ScriptedAI:
    """Answers by which stage of the pipeline is asking (recognised from its system prompt)."""

    name = "scripted"

    def __init__(self, reduce: dict, builds: list[str]):
        self.reduce, self.builds, self.calls = reduce, list(builds), []

    def complete(self, system, prompt, complexity="simple"):
        self.calls.append(system[:30])
        if system.startswith("You are JARVIS's study assistant"):
            return "CONCEPTS\n- fields are separated by commas\nPROCEDURES\n1. split\n2. strip"
        if system.startswith("You are JARVIS's study planner"):
            return json.dumps(self.reduce)
        return self.builds.pop(0) if self.builds else "no idea"


class Router:
    def __init__(self, p):
        self.p = p

    def active_provider(self):
        return self.p

    def describe(self):
        return "scripted"

    def refresh(self):
        return {}


REDUCE = {"summary": "CSV lines are split on a separator and trimmed.", "concepts": ["separator", "trim"],
          "procedures": ["split on the separator", "strip spaces"], "tools": ["str.split"], "prerequisites": [],
          "gaps": [], "plan": ["read docs", "write function", "test edge cases"], "executable": True,
          "skill_name": "split csv line", "skill_description": "Split one CSV line into trimmed fields.",
          "limitations": ["no quoted fields"]}


@pytest.fixture
def doc(tmp_path):
    p = tmp_path / "csv_notes.md"
    p.write_text("# CSV\nA CSV line has fields separated by commas. Trim spaces around each field.\n" * 20,
                 encoding="utf-8")
    return p


@pytest.fixture
def ai(jarvis):
    def make(reduce=REDUCE, builds=(build_reply(),)):
        p = ScriptedAI(dict(reduce), list(builds))
        jarvis.services.router = Router(p)
        return p
    jarvis.settings.set("learning.research_gaps", False, persist=False)
    yield make
    for d in list(project_dir("x").parent.glob("skill*_split_csv_line*")):
        shutil.rmtree(d, ignore_errors=True)


def learn(jarvis, objective, refs):
    eng = LearningEngine(jarvis.services)
    task = eng.start(objective, refs)
    return jarvis.services.tasks.wait(task.id, 120), eng.lib


# -- library ------------------------------------------------------------------------------
def test_library_stages_versions_rollback_and_approval(jarvis):
    lib = SkillLibrary(jarvis.store)
    sid, v1 = lib.save("Split CSV", "split", kind="code", stage="implemented", code="def run(): pass", tests="t")
    ok, msg = lib.approve(sid)
    assert not ok and "verified" in msg                      # untested code cannot be approved
    assert lib.record_tests(sid, v1, 2, 0, "2 passed") == "tested"   # too few tests to verify
    assert lib.record_tests(sid, v1, 4, 0, "4 passed") == "verified"
    assert lib.approve(sid)[0] and lib.get(sid)["effective_stage"] == "approved"
    _, v2 = lib.save("Split CSV", "split v2", kind="code", stage="implemented", code="def run(): return 1")
    assert v2 == 2 and not lib.get(sid)["approved"]            # a new version needs a new approval
    v3 = lib.rollback(sid, 1)
    s = lib.get(sid)
    assert v3 == 3 and s["stage"] == "verified" and s["code"] == "def run(): pass" and "rollback" in s["note"]
    lib.set_enabled(sid, False)
    assert not lib.approve(sid)[0] and lib.search("split csv") == []
    with pytest.raises(ValueError):
        lib.save("x", "y", stage="approved")


def test_procedure_skills_can_be_approved_once_understood(jarvis):
    lib = SkillLibrary(jarvis.store)
    sid, _ = lib.save("Edit video in Resolve", "cut and export", kind="procedure", stage="understood")
    assert lib.approve(sid)[0]


# -- sources ------------------------------------------------------------------------------
@pytest.mark.parametrize("url,vid", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=3", "dQw4w9WgXcQ"), ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://youtube.com/shorts/abcdefghijk", "abcdefghijk"), ("https://m.youtube.com/watch?v=abcdefghijk", "abcdefghijk"),
    ("https://example.com/watch?v=abcdefghijk", None)])
def test_youtube_ids(url, vid):
    assert src.youtube_id(url) == vid


def test_local_sources_skip_secrets(tmp_path):
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-secret", encoding="utf-8")
    with pytest.raises(src.SourceError):
        src.load(str(tmp_path / ".env"))
    proj = tmp_path / "proj"
    (proj / "node_modules" / "x").mkdir(parents=True)
    (proj / "node_modules" / "x" / "index.js").write_text("junk", encoding="utf-8")
    (proj / "README.md").write_text("# Demo\nHow it works", encoding="utf-8")
    (proj / "main.py").write_text("print('hi')", encoding="utf-8")
    (proj / "secrets.json").write_text('{"token": "x"}', encoding="utf-8")
    d = src.load(str(proj))
    assert d.kind == "project" and "main.py" in d.text and "node_modules" not in d.text
    assert d.text.index("README.md") < d.text.index("main.py")


def make_pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 144]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return bytes(out)


def test_pdf_text_is_extracted():
    title, text = src.pdf_text(make_pdf("Moving averages"), "ta.pdf")
    assert "Moving averages" in text


def _mock_get(monkeypatch, response):
    monkeypatch.setattr("jarvis.browser.web.safe_get", lambda url, timeout=20: response(url))


def test_web_restrictions_are_respected(monkeypatch):
    _mock_get(monkeypatch, lambda u: httpx.Response(403, request=httpx.Request("GET", u)))
    with pytest.raises(src.SourceError, match="does not bypass"):
        src.load_web("https://course.example/lesson")
    _mock_get(monkeypatch, lambda u: httpx.Response(200, text="<html><body>Subscribe to continue reading</body></html>",
                                                    headers={"content-type": "text/html"},
                                                    request=httpx.Request("GET", u)))
    with pytest.raises(src.SourceError, match="paywall"):
        src.load_web("https://news.example/a")


def test_robots_txt_is_honoured_for_pages_jarvis_found_itself(monkeypatch):
    def resp(u):
        if u.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nDisallow: /private", request=httpx.Request("GET", u))
        return httpx.Response(200, text="<html><title>T</title><body>" + "words " * 300 + "</body></html>",
                              headers={"content-type": "text/html"}, request=httpx.Request("GET", u))
    _mock_get(monkeypatch, resp)
    with pytest.raises(src.SourceError, match="robots"):
        src.load_web("https://site.example/private/page", discovered=True)
    assert src.load_web("https://site.example/private/page").kind == "web"   # the user's own link is read


def test_chunks_cover_text():
    text = "x" * 20000
    parts = src.chunks(text, 7000, 300)
    assert len(parts) == 3 and sum(len(p) for p in parts) >= 20000


# -- parsing helpers ---------------------------------------------------------------------------
def test_build_parsing_and_static_checks():
    b = parse_build(build_reply())
    assert b and "def run" in b["code"] and b["meta"]["name"] == "split csv line"
    assert parse_build("no format") is None
    assert code_problems("import subprocess\ndef run(): pass") == ["subprocess"]
    assert any("syntax" in p for p in code_problems("def run(:"))
    assert parse_pytest("3 passed, 1 failed in 0.1s") == (3, 1)
    assert parse_pytest("4 passed, 0 failed") == (4, 0)
    assert confidence_for("procedure", 0, 0, 5, 0, 1.0) <= 0.45
    assert confidence_for("code", 4, 0, 1, 0, 1.0) > confidence_for("code", 2, 2, 1, 0, 1.0)


# -- pipeline -------------------------------------------------------------------------------------
def test_learns_a_verified_skill_from_a_document(jarvis, ai, doc):
    ai()
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    assert task.status == COMPLETED, (task.error, [(s.description, s.status, s.output[:200]) for s in task.steps])
    s = lib.get("split csv line")
    assert s["kind"] == "code" and s["stage"] == "verified" and not s["approved"]
    assert s["test_results"]["passed"] == 4 and s["confidence"] >= 0.7
    assert s["sources"][0]["ref"] == str(doc) and s["sources"][0]["sha256"]
    assert "VERIFIED" in task.result and "Approve" in task.result
    assert any("run_python" == st.tool for st in task.steps)      # practice went through the permission gate


def test_failing_skill_is_repaired_as_a_new_version(jarvis, ai, doc):
    ai(builds=[build_reply(code=BUGGY_CODE), build_reply()])
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "verified" and s["current_version"] == 2
    assert lib.versions(s["id"])[1]["stage"] == "tested"           # v1 failed its tests, and that is kept
    assert any(st.description.startswith("Repair attempt 1") for st in task.steps)


def test_repair_may_correct_a_wrong_expectation_but_not_weaken_tests(jarvis, ai, doc):
    wrong = GOOD_TESTS.replace('assert run("") == []', 'assert run("") == {"error": "empty input"}')
    assert weakened(wrong, GOOD_TESTS) == ""                        # correcting an expectation is allowed
    dropped = GOOD_TESTS.split("def test_type")[0]
    assert "removed tests" in weakened(GOOD_TESTS, dropped)
    emptied = GOOD_TESTS.replace('assert run("a;b", sep=";") == ["a", "b"]', "assert True")
    assert "always-true" in weakened(GOOD_TESTS, emptied)
    hollow = GOOD_TESTS.replace('    assert run("") == []', "    run('')")
    assert "without assertions" in weakened(GOOD_TESTS, hollow)

    ai(builds=[build_reply(tests=wrong), build_reply()])           # the code was right; the repair fixes the test
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "verified" and "tests were corrected during repair" in s["limitations"]

    ai(builds=[build_reply(tests=wrong), build_reply(tests=dropped)])   # a repair that deletes a test is refused
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "tested" and any(st.description.startswith("Check repair") and st.status == "failed"
                                          for st in task.steps)


def test_dangerous_generated_code_is_never_run(jarvis, ai, doc):
    bad = build_reply(code="import subprocess\n" + GOOD_CODE)
    ai(builds=[bad, bad, bad])
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "tested" and s["test_results"]["passed"] == 0
    assert not any(st.tool == "run_python" for st in task.steps)
    assert "not verified" in task.result.lower() or "NOT" in task.result


def test_non_executable_topic_becomes_an_honest_procedure(jarvis, ai, doc):
    ai(reduce={**REDUCE, "executable": False, "skill_name": "video editing basics",
               "skill_description": "Cut, trim and export a video."})
    task, lib = learn(jarvis, "learn video editing from this tutorial", [str(doc)])
    s = lib.get("video editing basics")
    assert s["kind"] == "procedure" and s["stage"] == "understood" and s["confidence"] <= 0.45
    assert "UNDERSTOOD" in task.result and "not a tested ability" in task.result


def test_denied_practice_leaves_skill_untested(jarvis, ai, doc):
    ai()
    jarvis.approvals["answer"] = False
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "implemented" and "not approved" in s["limitations"]


def test_unreadable_sources_fail_the_task(jarvis, ai, tmp_path):
    ai()
    task, _ = learn(jarvis, "learn something", [str(tmp_path / "missing.md")])
    assert task.status == FAILED and "Could not read any source" in task.error


# -- commands, approval, execution -------------------------------------------------------------
def test_learn_command_and_user_only_approval_then_use(jarvis, ai, doc):
    ai()
    task = jarvis.orchestrator.handle(f"Jarvis, learn how to split CSV lines from {doc}", "chat")
    assert task is not None and jarvis.services.tasks.wait(task.id, 120).status == COMPLETED
    run = lambda: execute_tool(jarvis.services, "use_skill", {"name": "split csv line", "args": {"text": "x , y"}}, "engineer")
    r = run()
    assert not r.ok and "not been approved" in r.output
    # an agent/task cannot approve: only the user's own chat/voice message counts
    jarvis.orchestrator._learning_command("approve skill split csv line", "agent")
    assert not SkillLibrary(jarvis.store).get("split csv line")["approved"]
    jarvis.orchestrator.handle("approve skill split csv line", "chat")
    assert SkillLibrary(jarvis.store).get("split csv line")["approved"]
    r = run()
    assert r.ok and '["x", "y"]' in r.output
    assert any(e["action"] == "skill.approve" for e in jarvis.store.query("SELECT action FROM audit_log"))
    t = jarvis.orchestrator.handle("Jarvis, re-verify skill split csv line", "voice")
    assert t is not None and jarvis.services.tasks.wait(t.id, 120).status == COMPLETED


def test_skill_sources_change_detection(jarvis, ai, doc):
    ai()
    learn(jarvis, "learn how to split CSV lines", [str(doc)])
    r = execute_tool(jarvis.services, "check_skill_sources", {}, "assistant")
    assert r.ok and r.data["changed"] == 0
    doc.write_text("# CSV v2\nNew separator rules.", encoding="utf-8")
    r = execute_tool(jarvis.services, "check_skill_sources", {"name": "split csv line"}, "assistant")
    assert r.data["changed"] == 1 and "source changed" in SkillLibrary(jarvis.store).get("split csv line")["needs_review"]


def test_relevant_skills_appear_in_agent_instructions(jarvis, ai, doc):
    ai()
    learn(jarvis, "learn how to split CSV lines", [str(doc)])
    from jarvis.agents.base import system_prompt
    from jarvis.agents.registry import AGENTS

    p = system_prompt(jarvis.services, AGENTS["engineer"], "split this csv line for me")
    assert "split_csv_line [code, verified" in p and "use_skill" in p


def test_reverify_reruns_tests_and_withdraws_approval_on_failure(jarvis, ai, doc):
    ai()
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert lib.approve(s["id"])[0]
    eng = LearningEngine(jarvis.services)
    t = jarvis.services.tasks.wait(eng.reverify(s["id"]).id, 120)
    assert t.status == COMPLETED and "re-verified: 4 tests passed" in t.result
    assert any(st.tool == "run_python" for st in t.steps)          # through the permission gate
    assert lib.get(s["id"])["approved"]

    # the stored code breaks (e.g. edited by hand): re-verification catches it and withdraws the approval
    jarvis.services.store.execute("UPDATE skill_versions SET code=? WHERE skill_id=? AND version=?",
                                  (BUGGY_CODE, s["id"], s["current_version"]))
    t = jarvis.services.tasks.wait(eng.reverify(s["id"]).id, 120)
    after = lib.get(s["id"])
    assert t.status == FAILED and "approval was withdrawn" in t.error
    assert not after["approved"] and after["stage"] == "tested" and "re-verification failed" in after["needs_review"]

    jarvis.approvals["answer"] = False                               # a denied run changes nothing
    lib.mark_review(s["id"], "")
    t = jarvis.services.tasks.wait(eng.reverify(s["id"]).id, 120)
    assert t.status == FAILED and "not approved" in t.error and lib.get(s["id"])["needs_review"] == ""


def test_badly_formatted_repair_uses_the_next_attempt(jarvis, ai, doc):
    ai(builds=[build_reply(code=BUGGY_CODE), "Sure! Here is the fix: just strip the fields.", build_reply()])
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "verified", [(st.description, st.status) for st in task.steps]
    assert [st.status for st in task.steps if st.description.startswith("Repair attempt")] == ["failed", "done"]


def test_runaway_test_file_is_refused_then_rewritten(jarvis, ai, doc):
    huge = GOOD_TESTS + "".join(f"\ndef test_extra_{i}():\n    assert run('a,b') == ['a', 'b']\n" for i in range(200))
    ai(builds=[build_reply(tests=huge), build_reply()])      # the rewrite has fewer (4) tests, which is allowed here
    task, lib = learn(jarvis, "learn how to split CSV lines", [str(doc)])
    s = lib.get("split csv line")
    assert s["stage"] == "verified" and s["current_version"] == 2
    assert "far too long" in lib.version(s["id"], 1)["test_results"]["output"]
