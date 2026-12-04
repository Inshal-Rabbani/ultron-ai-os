"""Read-only proactive tools. Accepting, dismissing or snoozing an insight is the user's decision: no tool does it."""
from __future__ import annotations

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.proactive import detectors
from jarvis.proactive.engine import get_proactive
from jarvis.proactive.insights import CATEGORIES


def insights_text(rows: list[dict]) -> str:
    if not rows:
        return "Nothing needs attention right now."
    out = []
    for i in rows:
        line = f"[{i['id']}] {i['level'].upper()} ({CATEGORIES[i['category']]}): {i['title']}"
        if i["evidence"]:
            line += f"\n    evidence: {i['evidence'][:300]}"
        if i["action"]:
            line += f"\n    suggested action: {i['action']['label']} (the user says 'accept insight {i['id']}')"
        out.append(line)
    return "\n".join(out)


def register(reg: ToolRegistry) -> None:
    @tool(reg, "list_insights", "What needs the user's attention: stalled projects, overdue to-dos, failing jobs, "
          "operational problems, items awaiting their approval and suggested skills, each with its evidence. Only "
          "the user can accept, dismiss or snooze an insight.",
          {"category": {"type": "string", "enum": list(CATEGORIES)}, "rescan": {"type": "boolean"}})
    def list_insights(ctx: ToolContext, category: str | None = None, rescan: bool = False) -> ToolResult:
        eng = get_proactive(ctx.services)
        if rescan:
            eng.scan(notify=False)
        rows = eng.insights.list("open", category)
        return ToolResult(True, insights_text(rows), {"count": len(rows)}, True, "read from the insight store")

    @tool(reg, "project_progress", "Progress of the user's active projects: to-dos done/open/overdue, notes this "
          "week and the last activity, from their records.")
    def project_progress(ctx: ToolContext) -> ToolResult:
        rows = detectors.project_progress(ctx.services)
        return ToolResult(True, detectors.progress_text(rows), {"projects": len(rows)}, True, "computed from records")

    @tool(reg, "skill_recommendations", "Topics that keep coming up in the user's recent requests (or keep failing) "
          "and that no skill in the library covers yet. Suggestions only: learning one needs the user's go-ahead.")
    def skill_recommendations(ctx: ToolContext) -> ToolResult:
        eng = get_proactive(ctx.services)
        picks = detectors.skill_recommendations(ctx.services, cfg=eng.cfg())
        if not picks:
            return ToolResult(True, "No recurring topic without a skill in the last 30 days.", {}, True, "computed")
        text = "\n".join(f"- {p['term']}: {p['mentions']} request(s)" + (f", {p['failed']} failed" if p["failed"] else "")
                         + "; e.g. " + "; ".join(p["examples"]) for p in picks)
        return ToolResult(True, text, {"count": len(picks)}, True, "computed from task history")
