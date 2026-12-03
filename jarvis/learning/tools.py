"""Agent tools for the learning engine and skill library.

There is deliberately NO tool to approve a skill: approval for real-world use is a user action
(Skills page or the 'approve skill <name>' command typed or spoken by the user).
"""
from __future__ import annotations

import json
import time

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.learning.library import SkillLibrary
from jarvis.security.permissions import Risk

SKILL_RUNNER = r'''
import json, sys
sys.path.insert(0, ".")
import skill
args = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
result = skill.run(**args)
print("JARVIS_RESULT=" + json.dumps(result, default=str))
'''


def _lib(ctx: ToolContext) -> SkillLibrary:
    return SkillLibrary(ctx.services.store)


def _engine(ctx: ToolContext):
    from jarvis.learning.engine import LearningEngine

    eng = ctx.services.extras.get("learning_engine")
    if eng is None:
        eng = ctx.services.extras["learning_engine"] = LearningEngine(ctx.services)
    return eng


def describe(s: dict) -> str:
    when = time.strftime("%Y-%m-%d", time.localtime(s["last_verified"])) if s.get("last_verified") else "never"
    tr = s.get("test_results") or {}
    tests = f"{tr.get('passed', 0)}/{tr.get('total', 0)} tests passed" if tr.get("total") else "no tests run"
    flags = ("" if s["enabled"] else " DISABLED") + (f" NEEDS REVIEW: {s['needs_review']}" if s["needs_review"] else "")
    return (f"{s['name']} v{s['current_version']} [{s['kind']}] stage={s['effective_stage']} "
            f"confidence={s['confidence']:.0%} ({tests}; last verified {when}){flags}\n  {s['description']}")


def register(reg: ToolRegistry) -> None:
    @tool(reg, "learn_topic",
          "Start learning a topic or skill in the background from sources (YouTube links, web pages, PDFs, local files "
          "or project folders). With no sources, JARVIS searches the web. The result is a skill in the library with an "
          "honest stage (understood / tested / verified) and a report.",
          {"objective": {"type": "string", "description": "what to learn, in the user's words"},
           "sources": {"type": "array", "items": {"type": "string"}, "description": "URLs or file/folder paths"}},
          ["objective"], risk=Risk.WRITE, summary=lambda a: f"Learn: {a.get('objective', '')[:120]}")
    def learn_topic(ctx: ToolContext, objective: str, sources: list | None = None) -> ToolResult:
        task = _engine(ctx).start(objective, [str(s) for s in (sources or [])], source="agent")
        return ToolResult(True, f"Learning started in the background (task {task.id}). The report will appear in chat "
                                f"and the skill in the Skills page.", {"task_id": task.id}, True, "task queued")

    @tool(reg, "list_skills", "List the skills in JARVIS's skill library with stage, confidence and test results.",
          {"query": {"type": "string", "description": "optional search words"}})
    def list_skills(ctx: ToolContext, query: str = "") -> ToolResult:
        lib = _lib(ctx)
        rows = lib.search(query, 10, usable_only=False) if query else lib.list()
        if not rows:
            return ToolResult(True, "The skill library is empty." if not query else "No matching skills.")
        return ToolResult(True, "\n".join(describe(s) for s in rows[:30]))

    @tool(reg, "skill_info", "Show a skill's instructions, sources, tests, limitations and version history.",
          {"name": {"type": "string"}}, ["name"])
    def skill_info(ctx: ToolContext, name: str) -> ToolResult:
        lib = _lib(ctx)
        s = lib.get(name) or next(iter(lib.search(name, 1, usable_only=False)), None)
        if not s:
            return ToolResult(False, f"No skill named '{name}'", recoverable=True)
        srcs = "\n".join(f"  - {x.get('title', '')[:70]} ({x.get('kind')}) {x.get('ref')}" for x in s["sources"][:8])
        hist = ", ".join(f"v{v['version']}:{v['stage']}" + (f"({v['note']})" if v["note"] else "")
                         for v in lib.versions(s["id"])[:8])
        body = (f"{describe(s)}\nInstructions:\n{s['instructions'][:3000]}\nDependencies: {s['dependencies'] or 'none'}"
                f"\nPermissions: {s['permissions'] or 'none'}\nLimitations: {s['limitations'] or 'none recorded'}"
                f"\nSources:\n{srcs or '  none'}\nVersions: {hist}")
        if s["kind"] == "code":
            body += f"\nCode (skill.py):\n{s['code'][:2500]}"
        return ToolResult(True, body)

    @tool(reg, "use_skill",
          "Run an APPROVED code skill from the library in the sandbox with keyword arguments, and return its result. "
          "Procedure skills are not run; read them with skill_info and follow the steps with normal tools.",
          {"name": {"type": "string"}, "args": {"type": "object", "description": "keyword arguments for run()"}},
          ["name"], risk=Risk.EXECUTE, summary=lambda a: f"Run skill {a.get('name')} with {json.dumps(a.get('args') or {})[:150]}")
    def use_skill(ctx: ToolContext, name: str, args: dict | None = None) -> ToolResult:
        from jarvis.computer.shell import _run, project_dir, python_exe

        lib = _lib(ctx)
        s = lib.get(name)
        if not s:
            return ToolResult(False, f"No skill named '{name}'. Use list_skills.", recoverable=True)
        if s["kind"] != "code":
            return ToolResult(False, f"'{s['name']}' is a procedure, not executable. Use skill_info and follow it.")
        if not s["enabled"]:
            return ToolResult(False, f"'{s['name']}' is disabled.")
        if not s["approved"]:
            return ToolResult(False, f"'{s['name']}' is at stage '{s['stage']}' and has not been approved by the user "
                                     "for real use. Ask the user to review it on the Skills page.")
        d = project_dir(f"skillrun_{s['name']}")
        (d / "skill.py").write_text(s["code"], encoding="utf-8")
        (d / "_jarvis_run.py").write_text(SKILL_RUNNER, encoding="utf-8")
        payload = json.dumps(args or {})
        rc, out = _run([python_exe(), "-I", "-B", str(d / "_jarvis_run.py"), payload], d, 120, ctx)
        lib.record_use(s["id"])
        marker = [ln for ln in out.splitlines() if ln.startswith("JARVIS_RESULT=")]
        if rc == 0 and marker:
            result = marker[-1][len("JARVIS_RESULT="):]
            return ToolResult(True, f"{s['name']} v{s['current_version']} returned: {result[:4000]}",
                              {"result": result}, True, "skill ran and returned a result")
        lib.mark_review(s["id"], f"failed at {time.strftime('%Y-%m-%d %H:%M')}: exit {rc}")
        return ToolResult(False, f"Skill failed (exit {rc}):\n{out[-2000:]}", recoverable=False)

    @tool(reg, "check_skill_sources",
          "Re-read a skill's sources (or all skills' sources) and flag skills whose documentation changed or "
          "disappeared, so they get re-learned and re-verified.",
          {"name": {"type": "string", "description": "skill name, or empty for all"}})
    def check_skill_sources(ctx: ToolContext, name: str = "") -> ToolResult:
        from jarvis.learning import sources as src

        lib = _lib(ctx)
        skills = [lib.get(name)] if name else lib.list()
        skills = [s for s in skills if s]
        changed, ok, lines = 0, 0, []
        for s in skills:
            for ref in s["sources"][:6]:
                ctx.check_stop()
                try:
                    d = src.load(ref["ref"])
                    if d.sha256 != ref.get("sha256"):
                        changed += 1
                        lib.mark_review(s["id"], f"source changed: {ref.get('title', ref['ref'])[:80]}")
                        lines.append(f"CHANGED {s['name']}: {ref['ref']}")
                    else:
                        ok += 1
                except src.SourceError as e:
                    changed += 1
                    lib.mark_review(s["id"], f"source unavailable: {e}"[:200])
                    lines.append(f"UNAVAILABLE {s['name']}: {ref['ref']} ({e})")
        summary = f"{ok} source(s) unchanged, {changed} changed or unavailable across {len(skills)} skill(s)."
        return ToolResult(True, summary + ("\n" + "\n".join(lines) if lines else ""), {"changed": changed}, True,
                          "sources re-read")
