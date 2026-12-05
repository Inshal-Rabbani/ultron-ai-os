"""Read-only objective tools. Starting, resuming, cancelling or deleting an objective is the user's decision, so no
tool does it (an agent can't launch more autonomous work on its own)."""
from __future__ import annotations

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.objectives.engine import get_objectives


def register(reg: ToolRegistry) -> None:
    @tool(reg, "list_objectives", "The user's objectives (complex goals JARVIS plans, carries out with specialist "
          "agents and checks step by step): id, status and goal. Only the user starts, resumes or cancels them; to "
          "start one they say 'objective: <goal>'.")
    def list_objectives(ctx: ToolContext) -> ToolResult:
        eng = get_objectives(ctx.services)
        return ToolResult(True, eng.list_text(15), {"count": len(eng.list(15))}, True, "read from the objective store")

    @tool(reg, "objective_status", "One objective's progress: phase, each step's status and review, acceptance "
          "criteria results and the report path.", {"id": {"type": "string"}}, ["id"])
    def objective_status(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
        eng = get_objectives(ctx.services)
        obj = eng.get(id)
        if not obj:
            return ToolResult(False, f"No objective '{id}'.")
        crit = "".join(f"\n  {'met' if r['met'] else 'not met'}: {r['criterion']} ({r['evidence']})"
                       for r in obj["criteria_results"])
        return ToolResult(True, eng.text(obj) + (f"\nCriteria:{crit}" if crit else ""), {"status": obj["status"]},
                          True, "read from the objective store")
