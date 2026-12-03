"""Agent tools for self-improvement (V2.7). Agents can check health and propose changes; there is deliberately no tool
to deploy, roll back or approve anything: those are the user's decisions (Improvements page or the user's own
chat/voice command)."""
from __future__ import annotations

import time

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk


def _engine(ctx: ToolContext):
    from jarvis.selfimprove.engine import get_engine

    return get_engine(ctx.services)


def register(reg: ToolRegistry) -> None:
    @tool(reg, "self_health_report",
          "JARVIS's latest self check: errors, failing tasks, performance, dependencies, code quality, tests and "
          "skill suggestions, each with an id. Set refresh=true to run a new quick check (takes a few seconds).",
          {"refresh": {"type": "boolean"}})
    def self_health_report(ctx: ToolContext, refresh: bool = False) -> ToolResult:
        eng = _engine(ctx)
        if refresh:
            task = eng.start_check(full=False, source="agent")
            ctx.services.tasks.wait(task.id, 120)
        rep = eng.latest_report()
        if not rep:
            return ToolResult(True, "No self check has run yet. Call again with refresh=true.")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(rep["created"]))
        lines = [f"Self check ({rep['mode']}, {when}): {rep['summary']}"]
        for i in rep["issues"][:25]:
            lines.append(f"- [{i['id']}] {i['severity']} {i['kind']}: {i['title']}"
                         + (" (fixable)" if i["fixable"] else f" (suggestion: {i['suggestion']})"))
        return ToolResult(True, "\n".join(lines))

    @tool(reg, "list_improvements", "List JARVIS's self-improvement proposals and their status.", {})
    def list_improvements(ctx: ToolContext) -> ToolResult:
        rows = _engine(ctx).list(30)
        if not rows:
            return ToolResult(True, "No improvement proposals yet.")
        return ToolResult(True, "\n".join(f"- {p['id']} [{p['status']}] {p['title']}" for p in rows))

    @tool(reg, "propose_improvement",
          "Develop a change to JARVIS's own code on a separate git branch and test it (never deployed without the "
          "user's approval; security and permission code cannot be changed). Give issue_id from self_health_report "
          "and/or a request describing the improvement.",
          {"issue_id": {"type": "string"}, "request": {"type": "string"}}, [], risk=Risk.EXECUTE,
          summary=lambda a: f"Develop and test a change to JARVIS's code: {a.get('issue_id') or ''} "
                            f"{a.get('request', '')[:150]}")
    def propose_improvement(ctx: ToolContext, issue_id: str = "", request: str = "") -> ToolResult:
        try:
            task = _engine(ctx).start_proposal(request, issue_id, source="agent")
        except (ValueError, RuntimeError) as e:
            return ToolResult(False, str(e), recoverable=False)
        except Exception as e:  # noqa: BLE001 - e.g. no repository
            return ToolResult(False, f"Cannot develop changes: {e}", recoverable=False)
        return ToolResult(True, f"Developing the change in the background (task {task.id}). It will wait for the "
                                "user's approval on the Improvements page.", {"task_id": task.id}, True, "task queued")
