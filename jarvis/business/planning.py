"""Opportunities, experiments and support tickets.

Opportunity estimates are arithmetic on stated assumptions. Every assumption records where it came from ('you',
'ledger ...', 'research report ...', 'agent'), and results are labelled estimates. The AI may suggest risks, questions
and experiments (labelled as suggestions) but never supplies the numbers. Support replies are drafts only: JARVIS has
no tool that sends them.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
import uuid
from typing import Any

from jarvis.business.ledger import Ledger, LedgerError
from jarvis.business.money import MoneyError, fmt, from_minor, parse_amount

SCHEMA = """
CREATE TABLE IF NOT EXISTS biz_opportunities (
    id TEXT PRIMARY KEY, business_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    assumptions TEXT NOT NULL DEFAULT '{}', results TEXT NOT NULL DEFAULT '{}', suggestions TEXT NOT NULL DEFAULT '{}',
    report_id TEXT, status TEXT NOT NULL DEFAULT 'idea',   -- idea | evaluating | testing | go | no-go | parked
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS biz_experiments (
    id TEXT PRIMARY KEY, business_id TEXT NOT NULL, opportunity_id TEXT, hypothesis TEXT NOT NULL,
    metric TEXT NOT NULL, baseline REAL, target REAL, higher_is_better INTEGER NOT NULL DEFAULT 1,
    start TEXT, end TEXT, status TEXT NOT NULL DEFAULT 'planned',   -- planned | running | done | stopped
    result REAL, result_note TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS biz_tickets (
    id TEXT PRIMARY KEY, business_id TEXT NOT NULL, customer TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',  -- open | answered | closed
    draft TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL
);
"""

MONEY_KEYS = ("price", "unit_cost", "fixed_monthly", "one_time")
NUMBER_KEYS = ("units_per_month", "months")
LABELS = {"price": "price per unit", "unit_cost": "variable cost per unit", "units_per_month": "units sold per month",
          "fixed_monthly": "fixed costs per month", "one_time": "one-time investment", "months": "horizon (months)"}
DEFAULT_SCENARIOS = {"pessimistic": 0.5, "base": 1.0, "optimistic": 1.5}

SUGGEST_SYSTEM = (
    "You are JARVIS's business analyst helping the user evaluate an opportunity. You get the idea and the user's "
    "assumptions. Reply with ONE JSON object only: {\"risks\": [\"up to 6 concrete risks\"], \"questions\": [\"up to 5 "
    "questions the user should answer before investing\"], \"experiments\": [{\"hypothesis\": \"...\", \"metric\": "
    "\"what to measure\", \"how\": \"a cheap test that needs no spending or publishing without the user's approval\"}]}"
    ". Do not state market sizes, prices, costs or other figures as facts; if numbers matter, say which ones the user "
    "should find out.")

DRAFT_SYSTEM = ("You draft a reply to a customer for the user to review and send themselves. Be polite, specific and "
                "brief. Never promise refunds, discounts, delivery dates or anything the message does not establish; "
                "write [CHECK: ...] where the user must fill in or confirm a fact. Reply with the draft text only.")


def _num(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(k)?", s, re.I)
    if not m:
        raise MoneyError(f"not a number: {v!r}")
    return float(m.group(1)) * (1000 if m.group(2) else 1)


def evaluate(assumptions: dict, currency: str, scenarios: dict | None = None) -> dict:
    """Arithmetic on the given assumptions only. assumptions: {key: {"value": ..., "source": ...}} or {key: value}."""
    vals: dict[str, float] = {}
    missing = []
    for k in MONEY_KEYS + NUMBER_KEYS:
        a = assumptions.get(k)
        v = a.get("value") if isinstance(a, dict) else a
        if v in (None, ""):
            if k in ("one_time", "fixed_monthly"):
                vals[k] = 0.0
            elif k == "months":
                vals[k] = 12.0
            else:
                missing.append(LABELS[k])
            continue
        vals[k] = parse_amount(str(v), currency) if k in MONEY_KEYS else _num(v)
    if missing:
        return {"ok": False, "missing": missing, "note": "Give these numbers (yours, from the ledger or from research) "
                                                         "and JARVIS will compute the estimate."}
    unit_margin = vals["price"] - vals["unit_cost"]
    out: dict[str, Any] = {
        "ok": True, "currency": currency, "label": "estimate from the stated assumptions (not a forecast)",
        "unit_margin": round(unit_margin), "margin_pct": round(100 * unit_margin / vals["price"], 1) if vals["price"] else None,
        "break_even_units_per_month": (math.ceil(vals["fixed_monthly"] / unit_margin) if unit_margin > 0 else None),
        "scenarios": {}}
    if unit_margin <= 0:
        out["warning"] = "each unit loses money at this price and cost: no volume breaks even"
    for name, mult in (scenarios or DEFAULT_SCENARIOS).items():
        units = vals["units_per_month"] * float(mult)
        revenue = units * vals["price"]
        profit = units * unit_margin - vals["fixed_monthly"]
        horizon = profit * vals["months"] - vals["one_time"]
        out["scenarios"][name] = {
            "units_multiplier": float(mult), "units_per_month": round(units, 2),
            "revenue_per_month": round(revenue), "profit_per_month": round(profit),
            "profit_over_horizon": round(horizon), "months": int(vals["months"]),
            "payback_months": (round(vals["one_time"] / profit, 1) if profit > 0 and vals["one_time"] > 0 else
                               0 if profit > 0 else None),
            "roi_pct": round(100 * horizon / vals["one_time"], 1) if vals["one_time"] > 0 else None}
    return out


def describe(result: dict) -> str:
    if not result.get("ok"):
        return "Not enough information to estimate. Needed: " + ", ".join(result.get("missing", []))
    c = result["currency"]
    lines = [f"Estimate from the stated assumptions (not a forecast). Margin per unit {fmt(result['unit_margin'], c)}"
             + (f" ({result['margin_pct']}%)" if result["margin_pct"] is not None else "") + "; break-even "
             + (f"{result['break_even_units_per_month']} units/month" if result["break_even_units_per_month"] is not None
                else "not reachable at this price")]
    if result.get("warning"):
        lines.append("Warning: " + result["warning"])
    for name, s in result["scenarios"].items():
        pay = ("no payback" if s["payback_months"] is None else "no investment to pay back"
               if s["payback_months"] == 0 else f"payback in {s['payback_months']} months")
        lines.append(f"- {name} (units x{s['units_multiplier']:g}): {s['units_per_month']:g} units/month, revenue "
                     f"{fmt(s['revenue_per_month'], c)}/month, profit {fmt(s['profit_per_month'], c)}/month, "
                     f"{fmt(s['profit_over_horizon'], c)} over {s['months']} months; {pay}")
    return "\n".join(lines)


def ledger_baseline(ledger: Ledger, business: str | None = None, product: str | None = None,
                    months: int = 3) -> dict:
    """Assumptions drawn from real ledger data (last `months` full months), each with its source."""
    from jarvis.business.analytics import month_add

    b = ledger.business(business)
    cur = b["currency"]
    first = dt.date.today().replace(day=1)
    start = month_add(first, -months).isoformat()
    end = (first - dt.timedelta(days=1)).isoformat()
    rows = ledger.transactions(b["id"], "confirmed", start, end)
    src = f"ledger {start[:7]} to {end[:7]} ({len(rows)} rows)"
    out: dict[str, dict] = {}
    if product:
        p = ledger.product(product, b["id"])
        sales = [t for t in rows if t["product_id"] == p["id"] and t["kind"] == "income"]
        units = sum(t["quantity"] or 0 for t in sales)
        if units:
            out["units_per_month"] = {"value": f"{units / months:.2f}", "source": src}
            out["price"] = {"value": str(from_minor(round(sum(t["amount"] for t in sales) / units), cur)),
                            "source": src}
        if p["unit_cost"] is not None:
            out["unit_cost"] = {"value": str(from_minor(p["unit_cost"], cur)), "source": f"product record {p['name']}"}
    fixed = [t for t in rows if t["kind"] == "expense" and not t["product_id"]]
    if fixed:
        out["fixed_monthly"] = {"value": str(from_minor(round(sum(t["amount"] for t in fixed) / months), cur)),
                                "source": src + ", expenses not tied to a product"}
    return out


class Planner:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.store = ledger.store
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                self.store.execute(stmt)

    # -- opportunities ----------------------------------------------------------------------------
    def add_opportunity(self, title: str, description: str = "", assumptions: dict | None = None,
                        business: str | None = None, source: str = "you") -> str:
        b = self.ledger.business(business)
        oid = uuid.uuid4().hex[:8]
        now = time.time()
        self.store.execute("INSERT INTO biz_opportunities(id, business_id, title, description, created, updated) "
                           "VALUES (?,?,?,?,?,?)", (oid, b["id"], title.strip()[:200], description.strip(), now, now))
        if assumptions:
            self.set_assumptions(oid, assumptions, source)
        return oid

    def get_opportunity(self, oid: str) -> dict | None:
        rows = self.store.query("SELECT * FROM biz_opportunities WHERE id=?", (oid,))
        if not rows:
            return None
        r = rows[0]
        for k in ("assumptions", "results", "suggestions"):
            r[k] = json.loads(r[k] or "{}")
        return r

    def opportunities(self, business: str | None = None) -> list[dict]:
        b = self.ledger.business(business)
        return [self.get_opportunity(r["id"]) for r in self.store.query(
            "SELECT id FROM biz_opportunities WHERE business_id=? ORDER BY updated DESC", (b["id"],))]

    def set_assumptions(self, oid: str, values: dict, source: str = "you") -> dict:
        o = self.get_opportunity(oid)
        if not o:
            raise LedgerError(f"no opportunity {oid}")
        cur = self.store.query("SELECT currency FROM biz_businesses WHERE id=?", (o["business_id"],))[0]["currency"]
        a = dict(o["assumptions"])
        for k, v in values.items():
            if k not in LABELS:
                raise LedgerError(f"unknown assumption {k!r} (use: {', '.join(LABELS)})")
            entry = v if isinstance(v, dict) else {"value": v, "source": source}
            if entry.get("value") in (None, ""):
                a.pop(k, None)
                continue
            (parse_amount(str(entry["value"]), cur) if k in MONEY_KEYS else _num(entry["value"]))   # validate
            a[k] = {"value": str(entry["value"]), "source": entry.get("source") or source}
        results = evaluate(a, cur)
        self.store.execute("UPDATE biz_opportunities SET assumptions=?, results=?, status=CASE WHEN status='idea' "
                           "THEN 'evaluating' ELSE status END, updated=? WHERE id=?",
                           (json.dumps(a), json.dumps(results), time.time(), oid))
        return results

    def set_status(self, oid: str, status: str) -> None:
        if status not in ("idea", "evaluating", "testing", "go", "no-go", "parked"):
            raise LedgerError("status: idea, evaluating, testing, go, no-go or parked")
        self.store.execute("UPDATE biz_opportunities SET status=?, updated=? WHERE id=?", (status, time.time(), oid))

    def link_report(self, oid: str, report_id: str) -> None:
        self.store.execute("UPDATE biz_opportunities SET report_id=?, updated=? WHERE id=?",
                           (report_id, time.time(), oid))

    def suggest(self, oid: str, provider) -> dict:
        """AI suggestions (risks, questions, experiments) - labelled as suggestions, never as data."""
        from jarvis.research.engine import _json

        o = self.get_opportunity(oid)
        if provider is None:
            raise RuntimeError("no AI model available")
        assumptions = "\n".join(f"- {LABELS[k]}: {v['value']} (source: {v['source']})" for k, v in o["assumptions"].items())
        raw = provider.complete(SUGGEST_SYSTEM, f"Idea: {o['title']}\n{o['description']}\n\nAssumptions:\n"
                                                f"{assumptions or '(none yet)'}", "complex")
        d = _json(raw)
        s = {"risks": [str(x)[:300] for x in d.get("risks", [])][:6],
             "questions": [str(x)[:300] for x in d.get("questions", [])][:5],
             "experiments": [{"hypothesis": str(e.get("hypothesis", ""))[:300], "metric": str(e.get("metric", ""))[:120],
                              "how": str(e.get("how", ""))[:300]} for e in d.get("experiments", [])
                             if isinstance(e, dict) and e.get("hypothesis")][:4],
             "label": "AI suggestions to consider, not facts", "created": time.time()}
        if not (s["risks"] or s["questions"] or s["experiments"]):
            raise RuntimeError("the model's reply had no usable suggestions")
        self.store.execute("UPDATE biz_opportunities SET suggestions=?, updated=? WHERE id=?",
                           (json.dumps(s), time.time(), oid))
        return s

    # -- experiments ------------------------------------------------------------------------------
    def add_experiment(self, hypothesis: str, metric: str, target: float | None = None, baseline: float | None = None,
                       higher_is_better: bool = True, opportunity: str | None = None, start: str = "", end: str = "",
                       business: str | None = None) -> str:
        b = self.ledger.business(business)
        eid = uuid.uuid4().hex[:8]
        now = time.time()
        self.store.execute("INSERT INTO biz_experiments(id, business_id, opportunity_id, hypothesis, metric, baseline,"
                           " target, higher_is_better, start, end, status, created, updated) VALUES "
                           "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (eid, b["id"], opportunity, hypothesis.strip(), metric.strip(), baseline, target,
                            int(higher_is_better), start or None, end or None, "running" if start else "planned",
                            now, now))
        if opportunity:
            self.store.execute("UPDATE biz_opportunities SET status='testing', updated=? WHERE id=? AND status IN "
                               "('idea','evaluating')", (now, opportunity))
        return eid

    def experiments(self, business: str | None = None) -> list[dict]:
        b = self.ledger.business(business)
        return [dict(e, verdict=verdict(e)) for e in self.store.query(
            "SELECT * FROM biz_experiments WHERE business_id=? ORDER BY updated DESC", (b["id"],))]

    def record_result(self, eid: str, value: float, note: str = "") -> dict:
        """The measured result, entered by the user (JARVIS never fills this in)."""
        self.store.execute("UPDATE biz_experiments SET result=?, result_note=?, status='done', end=COALESCE(end, ?), "
                           "updated=? WHERE id=?", (float(value), note.strip(), dt.date.today().isoformat(),
                                                    time.time(), eid))
        e = self.store.query("SELECT * FROM biz_experiments WHERE id=?", (eid,))[0]
        return dict(e, verdict=verdict(e))

    # -- support ------------------------------------------------------------------------------------
    def add_ticket(self, subject: str, body: str = "", customer: str = "", channel: str = "",
                   business: str | None = None) -> str:
        b = self.ledger.business(business)
        tid = uuid.uuid4().hex[:8]
        now = time.time()
        self.store.execute("INSERT INTO biz_tickets(id, business_id, customer, channel, subject, body, created, updated)"
                           " VALUES (?,?,?,?,?,?,?,?)", (tid, b["id"], customer, channel, subject, body, now, now))
        return tid

    def tickets(self, business: str | None = None, status: str = "") -> list[dict]:
        b = self.ledger.business(business)
        return self.store.query("SELECT * FROM biz_tickets WHERE business_id=?" + (" AND status=?" if status else "")
                                + " ORDER BY created DESC", (b["id"], status) if status else (b["id"],))

    def set_ticket_status(self, tid: str, status: str) -> None:
        if status not in ("open", "answered", "closed"):
            raise LedgerError("status: open, answered or closed")
        self.store.execute("UPDATE biz_tickets SET status=?, updated=? WHERE id=?", (status, time.time(), tid))

    def draft_reply(self, tid: str, provider) -> str:
        """A draft for the user to review and send themselves; JARVIS sends nothing."""
        t = self.store.query("SELECT * FROM biz_tickets WHERE id=?", (tid,))
        if not t:
            raise LedgerError(f"no ticket {tid}")
        if provider is None:
            raise RuntimeError("no AI model available")
        t = t[0]
        from jarvis.security.guard import detect_injection, wrap_untrusted

        msg = wrap_untrusted(f"customer message ({t['channel'] or 'unknown channel'})",
                             f"Subject: {t['subject']}\n\n{t['body']}")
        draft = provider.complete(DRAFT_SYSTEM, msg, "simple").strip()
        found = promises(draft)
        if found:                      # one retry: commitments are the user's decision, not the model's
            draft = provider.complete(DRAFT_SYSTEM, msg + "\n\nYour previous draft promised: " + "; ".join(found)
                                      + ". Rewrite it without promising these; where the customer asks for them, say "
                                        "you will check, or write [CHECK: ...].", "simple").strip()
            found = promises(draft)
        notes = []
        inj = detect_injection(f"{t['subject']}\n{t['body']}")
        if inj:
            notes.append(f"[NOTE: the customer's message contains text aimed at an AI ({inj[0]!r}); it was ignored.]")
        if found:
            notes.append("[CHECK: this draft still commits to: " + "; ".join(found) + ". Only send that if you "
                         "decide to offer it.]")
        draft = "\n".join(notes + [draft]) if notes else draft
        self.store.execute("UPDATE biz_tickets SET draft=?, updated=? WHERE id=?", (draft, time.time(), tid))
        return draft


_PROMISE = re.compile(
    r"\b(?:we|i)(?:'ll|’ll| will| shall| can| are (?:happy|glad|able) to| would be (?:happy|glad) to| have "
    r"(?:issued|processed|sent|refunded))\b[^.!?\n]{0,60}?\b(?:refund\w*|reimburs\w*|replac\w*|discount\w*|coupon\w*|"
    r"voucher\w*|credit\w*|compensat\w*|free\b|deliver\w*|ship\w*|money back)", re.I)
_HEDGE = re.compile(r"\b(?:check|see (?:if|whether)|look into|whether|if|confirm|review|investigat\w*|ask)\b", re.I)
_OFFER = re.compile(r"\d+\s*%\s*(?:off|discount)|\b(?:discount|coupon|voucher|promo)\s+code\b", re.I)


def promises(draft: str) -> list[str]:
    """Commitments (refunds, discounts, replacements, delivery dates...) in a draft. [CHECK: ...] markers are scanned
    too: a model told not to promise a refund will otherwise write '[CHECK: we will process a full refund]'."""
    text = draft or ""
    found = [m.group(0).strip() for m in _PROMISE.finditer(text) if not _HEDGE.search(m.group(0))]
    found += [m.group(0) for m in _OFFER.finditer(text)]
    return list(dict.fromkeys(found))[:5]


def verdict(e: dict) -> str:
    if e["result"] is None:
        return "no result yet" if e["status"] != "stopped" else "stopped without a result"
    if e["target"] is None:
        return "result recorded (no target was set)"
    met = e["result"] >= e["target"] if e["higher_is_better"] else e["result"] <= e["target"]
    vs = ""
    if e["baseline"] not in (None, 0):
        vs = f"; {100 * (e['result'] - e['baseline']) / abs(e['baseline']):+.1f}% vs baseline"
    return ("target met" if met else "target not met") + f" ({e['result']:g} vs target {e['target']:g}{vs})"
