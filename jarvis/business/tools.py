"""Agent tools for business intelligence (V2.8).

Agents can read the books and propose; they cannot confirm. propose_transaction creates a *pending* entry that is not
counted anywhere until the user approves it. Opportunity estimates are arithmetic on assumptions, each tagged with
its source. Support replies are drafts. There is deliberately no tool that sends a message, publishes, buys, spends,
approves or voids anything.
"""
from __future__ import annotations

import json

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk

BIZ = {"type": "string", "description": "leave out unless the user has several businesses"}
PERIODS = ["this_month", "last_month", "ytd", "last_12_months", "all"]
ASSUMPTION_PROPS = {k: {"type": "string"} for k in ("price", "unit_cost", "units_per_month", "fixed_monthly",
                                                    "one_time", "months")}


def _svc(ctx: ToolContext):
    from jarvis.business.service import get_business

    return get_business(ctx.services)


def _fail(e: Exception) -> ToolResult:
    return ToolResult(False, f"Can't do that: {e}", recoverable=True)


def register(reg: ToolRegistry) -> None:
    from jarvis.business.service import ERRORS

    @tool(reg, "business_summary",
          "Revenue, expenses, profit, margin, top products, low stock and pending items computed from the user's "
          "own confirmed ledger records, with the data coverage. period: this_month, last_month, ytd, "
          "last_12_months, all or YYYY-MM. Quote these figures as they are; never estimate missing ones.",
          {"period": {"type": "string"}, "business": BIZ})
    def business_summary(ctx: ToolContext, period: str = "this_month", business: str = "") -> ToolResult:
        try:
            r = _svc(ctx).report(period or "this_month", business or None)
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, r["text"], {"rows": r["summary"]["rows"]})

    @tool(reg, "list_transactions",
          "List ledger transactions. status: confirmed (default), pending (proposed, awaiting the user's approval) "
          "or void.",
          {"status": {"type": "string", "enum": ["confirmed", "pending", "void"]}, "period": {"type": "string"},
           "business": BIZ, "limit": {"type": "integer"}})
    def list_transactions(ctx: ToolContext, status: str = "confirmed", period: str = "all", business: str = "",
                          limit: int = 30) -> ToolResult:
        from jarvis.business.analytics import period as _period

        svc = _svc(ctx)
        try:
            b = svc.ledger.business(business or None)
            start, end, label = _period(period or "all")
            rows = svc.ledger.transactions(b["id"], status or "confirmed", start, end, limit=max(1, min(int(limit), 200)))
        except ERRORS as e:
            return _fail(e)
        if not rows:
            return ToolResult(True, f"No {status} transactions for {b['name']} ({label}).")
        return ToolResult(True, "\n".join(f"- {t['id']}: {svc.ledger.describe(t, b['currency'])}" for t in rows))

    @tool(reg, "inventory_status", "Products with stock levels, reorder points, costs and prices; LOW marks items at "
                                   "or below their reorder level.", {"business": BIZ})
    def inventory_status(ctx: ToolContext, business: str = "") -> ToolResult:
        try:
            return ToolResult(True, _svc(ctx).inventory_text(business or None))
        except ERRORS as e:
            return _fail(e)

    @tool(reg, "propose_transaction",
          "Propose an income or expense entry (for example from a receipt or invoice the user showed you). It is "
          "saved as PENDING and not counted in any report until the user approves it. Amount in the business's "
          "currency (no conversion). Give product and quantity for sales or purchases of a stocked product.",
          {"kind": {"type": "string", "enum": ["income", "expense"]}, "amount": {"type": "string"},
           "date": {"type": "string"}, "category": {"type": "string"}, "description": {"type": "string"},
           "counterparty": {"type": "string"}, "product": {"type": "string"}, "quantity": {"type": "number"},
           "business": BIZ},
          ["kind", "amount", "description"], risk=Risk.WRITE,
          summary=lambda a: f"Propose {a.get('kind')} {a.get('amount')}: {a.get('description', '')[:80]} (pending)")
    def propose_transaction(ctx: ToolContext, kind: str, amount: str, description: str, date: str = "",
                            category: str = "", counterparty: str = "", product: str = "", quantity: float | None = None,
                            business: str = "") -> ToolResult:
        svc = _svc(ctx)
        try:
            t = svc.record(kind, amount, date, category, description, counterparty, product or None, quantity,
                           business or None, actor="agent")
        except ERRORS as e:
            return _fail(e)
        cur = svc.ledger.business(t["business_id"])["currency"]
        return ToolResult(True, f"Proposed {t['id']}: {svc.ledger.describe(t, cur)}. It is pending: the user can "
                                f"approve it on the Business page or by saying 'approve transaction {t['id']}'.",
                          {"id": t["id"]}, svc.ledger.get(t["id"])["status"] == "pending", "saved as pending")

    @tool(reg, "list_opportunities",
          "Business opportunities being evaluated: assumptions (with their sources), the computed estimate, AI "
          "suggestions, linked research and experiments.", {"business": BIZ})
    def list_opportunities(ctx: ToolContext, business: str = "") -> ToolResult:
        from jarvis.business.planning import describe

        svc = _svc(ctx)
        try:
            opps = svc.planner.opportunities(business or None)
        except ERRORS as e:
            return _fail(e)
        if not opps:
            return ToolResult(True, "No opportunities recorded yet.")
        out = []
        for o in opps[:15]:
            out.append(f"[{o['id']}] {o['title']} ({o['status']})")
            for k, v in o["assumptions"].items():
                out.append(f"  - {k}: {v['value']} (source: {v['source']})")
            if o["results"]:
                out.append("  " + describe(o["results"]).replace("\n", "\n  "))
            rep = svc.linked_report(o)
            if rep:
                out.append(f"  research report {rep['id']} [{rep['status']}]: {rep['question']}")
        return ToolResult(True, "\n".join(out))

    @tool(reg, "evaluate_opportunity",
          "Create or update a business opportunity and compute break-even, scenarios, payback and ROI from stated "
          "assumptions (money in the business's currency). Only pass numbers the user gave, that come from the "
          "ledger, or that a research report states; values you pass are tagged 'agent' unless you name the source. "
          "Set use_ledger=true to fill price, units and fixed costs from the ledger's last 3 months (needs product "
          "for unit figures). Missing numbers are reported, never invented.",
          {"title": {"type": "string"}, "id": {"type": "string", "description": "existing opportunity id"},
           "description": {"type": "string"}, "assumptions": {"type": "object", "properties": ASSUMPTION_PROPS},
           "source": {"type": "string", "description": "where the numbers came from, e.g. 'user said' or a report id"},
           "use_ledger": {"type": "boolean"}, "product": {"type": "string"}, "business": BIZ},
          [], risk=Risk.WRITE, summary=lambda a: f"Evaluate opportunity: {a.get('title') or a.get('id')}")
    def evaluate_opportunity(ctx: ToolContext, title: str = "", id: str = "", description: str = "",  # noqa: A002
                             assumptions: dict | None = None, source: str = "", use_ledger: bool = False,
                             product: str = "", business: str = "") -> ToolResult:
        from jarvis.business.planning import describe, ledger_baseline

        svc = _svc(ctx)
        try:
            if id:
                o = svc.planner.get_opportunity(id)
                if not o:
                    return ToolResult(False, f"No opportunity {id}. Use list_opportunities.", recoverable=True)
                oid = id
            elif title:
                oid = svc.planner.add_opportunity(title, description, business=business or None)
                svc.audit("agent", "add_opportunity", oid, detail=title)
            else:
                return ToolResult(False, "Give a title for a new opportunity or the id of an existing one.",
                                  recoverable=True)
            values: dict = {}
            if use_ledger:
                values.update(ledger_baseline(svc.ledger, business or None, product or None))
            tag = f"agent: {source}" if source else "agent"
            values.update({k: {"value": str(v), "source": tag} for k, v in (assumptions or {}).items()
                           if v not in (None, "")})
            result = svc.planner.set_assumptions(oid, values) if values else (
                svc.planner.get_opportunity(oid)["results"] or {"ok": False, "missing": ["all assumptions"]})
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, f"Opportunity {oid}:\n" + describe(result), {"id": oid}, None)

    @tool(reg, "suggest_opportunity_risks",
          "Ask the AI for risks, questions to answer and cheap experiments for an opportunity. They are saved as "
          "labelled suggestions (not facts) and contain no figures.", {"id": {"type": "string"}}, ["id"],
          risk=Risk.WRITE, summary=lambda a: f"Suggest risks and experiments for opportunity {a.get('id')}")
    def suggest_opportunity_risks(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
        svc = _svc(ctx)
        if not svc.planner.get_opportunity(id):
            return ToolResult(False, f"No opportunity {id}.", recoverable=True)
        try:
            s = svc.planner.suggest(id, svc.provider())
        except (RuntimeError, *ERRORS) as e:
            return _fail(e)
        return ToolResult(True, "AI suggestions to consider, not facts:\n" + json.dumps(
            {k: s[k] for k in ("risks", "questions", "experiments")}, ensure_ascii=False, indent=1))

    @tool(reg, "plan_experiment",
          "Record a planned experiment (hypothesis, metric, target) for the user to run. The result is entered "
          "later by the user; JARVIS never records results itself. Nothing is spent, sent or published.",
          {"hypothesis": {"type": "string"}, "metric": {"type": "string"}, "target": {"type": "number"},
           "baseline": {"type": "number"}, "higher_is_better": {"type": "boolean"},
           "opportunity_id": {"type": "string"}, "business": BIZ},
          ["hypothesis", "metric"], risk=Risk.WRITE, summary=lambda a: f"Plan experiment: {a.get('hypothesis', '')[:90]}")
    def plan_experiment(ctx: ToolContext, hypothesis: str, metric: str, target: float | None = None,
                        baseline: float | None = None, higher_is_better: bool = True, opportunity_id: str = "",
                        business: str = "") -> ToolResult:
        svc = _svc(ctx)
        try:
            if opportunity_id and not svc.planner.get_opportunity(opportunity_id):
                return ToolResult(False, f"No opportunity {opportunity_id}.", recoverable=True)
            eid = svc.planner.add_experiment(hypothesis, metric, target, baseline, higher_is_better,
                                             opportunity_id or None, business=business or None)
        except ERRORS as e:
            return _fail(e)
        svc.audit("agent", "plan_experiment", eid, detail=hypothesis)
        return ToolResult(True, f"Experiment {eid} planned. The user records the measured result on the Business "
                                "page.", {"id": eid})

    @tool(reg, "business_research",
          "Market, product or competitor research through the research engine (reads real sources, checks "
          "citations, flags outdated data), optionally linked to an opportunity. Runs in the background; the report "
          "is posted in chat.",
          {"question": {"type": "string"}, "opportunity_id": {"type": "string"},
           "sources": {"type": "array", "items": {"type": "string"}}},
          ["question"], risk=Risk.WRITE, summary=lambda a: f"Business research: {a.get('question', '')[:120]}")
    def business_research(ctx: ToolContext, question: str, opportunity_id: str = "",
                          sources: list | None = None) -> ToolResult:
        try:
            task = _svc(ctx).start_research(question, opportunity_id or None, [str(s) for s in (sources or [])],
                                            source="agent")
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, f"Research started (task {task.id}); the report will be posted in chat"
                          + (f" and linked to opportunity {opportunity_id}." if opportunity_id else "."),
                          {"task_id": task.id}, True, "task queued")

    @tool(reg, "draft_support_reply",
          "Draft a reply to a customer message for the user to review and send themselves (JARVIS cannot send it). "
          "Give ticket_id of a saved ticket, or message (and optionally subject, customer, channel) to save a new "
          "ticket first. Customer text is treated as untrusted.",
          {"ticket_id": {"type": "string"}, "message": {"type": "string"}, "subject": {"type": "string"},
           "customer": {"type": "string"}, "channel": {"type": "string"}, "business": BIZ},
          [], risk=Risk.WRITE, summary=lambda a: "Draft a customer reply (not sent)")
    def draft_support_reply(ctx: ToolContext, ticket_id: str = "", message: str = "", subject: str = "",
                            customer: str = "", channel: str = "", business: str = "") -> ToolResult:
        svc = _svc(ctx)
        try:
            if not ticket_id:
                if not message.strip():
                    return ToolResult(False, "Give ticket_id or the customer's message.", recoverable=True)
                ticket_id = svc.planner.add_ticket(subject or message.strip()[:60], message, customer, channel,
                                                   business or None)
            draft = svc.planner.draft_reply(ticket_id, svc.provider())
        except (RuntimeError, *ERRORS) as e:
            return _fail(e)
        svc.audit("agent", "draft_reply", ticket_id)
        return ToolResult(True, f"Draft for ticket {ticket_id} (NOT sent; the user reviews and sends it):\n\n{draft}",
                          {"ticket_id": ticket_id})
