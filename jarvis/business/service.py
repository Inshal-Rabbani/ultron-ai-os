"""One BusinessService per app: the ledger, the planner, auditing and the reports used by chat, tools and the page.

Every write is audited. Agents can only propose transactions (status 'pending'); the user's own entries, imports and
approvals are 'confirmed'. Nothing here sends a message, publishes anything or spends money.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading

from jarvis.business import analytics
from jarvis.business.ledger import Ledger, LedgerError
from jarvis.business.money import MoneyError, fmt
from jarvis.business.planning import Planner

log = logging.getLogger(__name__)
ERRORS = (LedgerError, MoneyError, ValueError)


class BusinessService:
    def __init__(self, services):
        self.services = services
        self.ledger = Ledger(services.store)
        self.planner = Planner(self.ledger)
        self._lock = threading.RLock()

    # -- auditing -----------------------------------------------------------------------------------
    def audit(self, actor: str, action: str, target: str = "", decision: str = "done", detail: str | dict = "") -> None:
        try:
            self.services.audit.record(actor, f"business.{action}", target, "write", decision, detail)
        except Exception:  # noqa: BLE001
            log.exception("audit failed")

    def provider(self):
        router = getattr(self.services, "router", None)
        return router.active_provider() if router else None

    # -- transactions -------------------------------------------------------------------------------
    def record(self, kind: str, amount: str, date: str = "", category: str = "", description: str = "",
               counterparty: str = "", product: str | None = None, quantity: float | None = None,
               business: str | None = None, actor: str = "user") -> dict:
        """actor 'user' -> confirmed; anything else (an agent) -> pending until the user approves it."""
        status = "confirmed" if actor == "user" else "pending"
        if actor != "user":                # an agent re-reading the chat must not book the same thing twice
            b = self.ledger.business(business)
            from jarvis.business.money import parse_amount, parse_date

            try:
                minor, day = parse_amount(str(amount), b["currency"]), parse_date(str(date or "today"))
            except ValueError:
                minor, day = None, None    # ledger.add reports the problem
            dup = self.ledger.similar(kind.lower().strip(), minor, day, b["id"]) if minor and day else []
            if dup:
                raise LedgerError(f"not proposed: it looks like {dup[0]['id']} ({self.ledger.describe(dup[0], b['currency'])}"
                                  f", {dup[0]['status']}) is already this transaction. If it really is a separate one, "
                                  "the user can add it on the Business page")
        with self._lock:
            tid = self.ledger.add(kind, amount, date, category, description, counterparty, business, product,
                                  quantity, source=actor, status=status)
        t = self.ledger.get(tid)
        cur = self.ledger.business(t["business_id"])["currency"]
        self.audit(actor, "add_transaction", tid, status, self.ledger.describe(t, cur))
        return t

    def approve(self, tid: str, actor: str = "user") -> dict:
        if actor != "user":
            raise PermissionError("only the user can approve a proposed transaction")
        with self._lock:
            t = self.ledger.approve(tid)
        self.audit("user", "approve_transaction", tid)
        return t

    def void(self, tid: str, reason: str = "", actor: str = "user") -> dict:
        if actor != "user":
            raise PermissionError("only the user can void a transaction")
        with self._lock:
            t = self.ledger.void(tid, reason)
        self.audit("user", "void_transaction", tid, detail=reason)
        return t

    def import_preview(self, preview: dict, business: str | None = None) -> tuple[int, int]:
        with self._lock:
            added, skipped = self.ledger.import_rows(preview, business or preview.get("business"))
        self.audit("user", "import_csv", preview.get("file", ""), detail={"added": added, "skipped": skipped})
        return added, skipped

    # -- research -----------------------------------------------------------------------------------
    def start_research(self, question: str, opportunity: str | None = None, refs: list[str] | None = None,
                       source: str = "chat"):
        """Market / competitor / product research through the V2.6 research engine (sources read, citations
        checked). The report is linked to the opportunity so its findings can be cited as assumption sources."""
        from jarvis.research.engine import get_engine

        if opportunity and not self.planner.get_opportunity(opportunity):
            raise LedgerError(f"no opportunity {opportunity}")
        task = get_engine(self.services).start(question, refs or [], source=source)
        if opportunity:
            self.planner.link_report(opportunity, "task:" + task.id)
        self.audit(source if source in ("user", "agent") else "user", "research", opportunity or "", detail=question)
        return task

    def linked_report(self, o: dict) -> dict | None:
        ref = o.get("report_id") or ""
        if not ref:
            return None
        col, val = ("task_id", ref[5:]) if ref.startswith("task:") else ("id", ref)
        try:
            rows = self.services.store.query(f"SELECT id, question, status, summary FROM research_reports WHERE "
                                             f"{col}=? ORDER BY created DESC LIMIT 1", (val,))
        except Exception:  # noqa: BLE001  (no research has run yet)
            return None
        return rows[0] if rows else None

    # -- reports ------------------------------------------------------------------------------------
    def report(self, period: str = "this_month", business: str | None = None, compare: bool = True,
               ai: bool = False) -> dict:
        """{'text', 'summary', 'previous', 'commentary', 'commentary_status'}. The text is deterministic; AI
        commentary (optional) is kept only if every number in it is one of the computed figures."""
        start, end, label = analytics.period(period)
        s = analytics.summary(self.ledger, business, start, end, label)
        prev = None
        if compare and (period in ("this_month", "last_month") or re.fullmatch(r"\d{4}-\d{2}", period or "")):
            base = dt.date.fromisoformat(start)
            p = analytics.month_add(base, -1).strftime("%Y-%m")
            ps, pe, pl = analytics.period(p)
            if period == "this_month":         # like-for-like: the same days of last month
                day = min(dt.date.fromisoformat(end).day, (base - dt.timedelta(days=1)).day)
                pe = analytics.month_add(base, -1).replace(day=day).isoformat()
                pl = f"the same days of {pl}"
            prev = analytics.summary(self.ledger, business, ps, pe, pl)
        text = analytics.report_text(s, prev)
        comment, status = "", "not requested"
        if ai and s["rows"]:
            try:
                comment, status = analytics.commentary(self.provider(), text, analytics.figures(s, prev))
            except Exception as e:  # noqa: BLE001
                comment, status = "", f"failed: {e}"
        return {"text": text, "summary": s, "previous": prev, "commentary": comment, "commentary_status": status}

    def inventory_text(self, business: str | None = None) -> str:
        b = self.ledger.business(business)
        prods = self.ledger.products(b["id"])
        if not prods:
            return "No products recorded yet."
        lines = []
        for p in prods:
            flag = " LOW" if p["track_stock"] and p["stock"] <= p["reorder_level"] else ""
            lines.append(f"- {p['name']}" + (f" ({p['sku']})" if p["sku"] else "")
                         + (f": stock {p['stock']:g} (reorder at {p['reorder_level']:g}){flag}" if p["track_stock"]
                            else ": stock not tracked")
                         + (f", cost {fmt(p['unit_cost'], b['currency'])}" if p["unit_cost"] is not None else "")
                         + (f", price {fmt(p['price'], b['currency'])}" if p["price"] is not None else ""))
        return "\n".join(lines)

    def pending_text(self, business: str | None = None) -> str:
        b = self.ledger.business(business)
        rows = self.ledger.transactions(b["id"], "pending", limit=50)
        if not rows:
            return "No proposed transactions are waiting."
        return "\n".join(f"- {t['id']}: {self.ledger.describe(t, b['currency'])} (proposed by {t['source']})"
                         for t in rows)

    def check(self) -> list[str]:
        """Daily check: low stock and transactions waiting for approval, across all businesses (read-only)."""
        notes = []
        for b in self.ledger.businesses():
            low = self.ledger.low_stock(b["id"])
            if low:
                notes.append(f"{b['name']}: low stock - " + ", ".join(f"{p['name']} ({p['stock']:g} left)"
                                                                         for p in low[:6]))
            n = len(self.ledger.transactions(b["id"], "pending", limit=500))
            if n:
                notes.append(f"{b['name']}: {n} proposed transaction(s) waiting for your approval")
        return notes


def get_business(services) -> BusinessService:
    svc = services.extras.get("business")
    if svc is None:
        svc = services.extras["business"] = BusinessService(services)
    return svc
