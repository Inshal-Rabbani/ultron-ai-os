"""Sales analytics and revenue reporting. Every figure is computed from confirmed ledger rows and comes with its data
coverage (how many rows, which dates). AI commentary is optional and is checked: any number in it that is not one of
the computed figures gets the commentary rejected."""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from decimal import Decimal

from jarvis.business.ledger import Ledger
from jarvis.business.money import decimals, fmt, from_minor


def month_add(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, 1)


def period(name: str, today: dt.date | None = None) -> tuple[str, str, str]:
    """(start, end, label) for this_month | last_month | ytd | last_12_months | all | YYYY-MM."""
    today = today or dt.date.today()
    first = today.replace(day=1)
    if name == "this_month":
        return first.isoformat(), today.isoformat(), first.strftime("%B %Y") + " (to date)"
    if name == "last_month":
        s = month_add(first, -1)
        return s.isoformat(), (first - dt.timedelta(days=1)).isoformat(), s.strftime("%B %Y")
    if name == "ytd":
        return dt.date(today.year, 1, 1).isoformat(), today.isoformat(), f"{today.year} to date"
    if name == "last_12_months":
        return month_add(first, -11).isoformat(), today.isoformat(), "the last 12 months"
    m = re.fullmatch(r"(\d{4})-(\d{2})", name or "")
    if m:
        s = dt.date(int(m.group(1)), int(m.group(2)), 1)
        return s.isoformat(), (month_add(s, 1) - dt.timedelta(days=1)).isoformat(), s.strftime("%B %Y")
    return "0000-01-01", today.isoformat(), "all time"


def summary(ledger: Ledger, business: str | None = None, start: str = "", end: str = "", label: str = "") -> dict:
    b = ledger.business(business)
    cur = b["currency"]
    rows = ledger.transactions(b["id"], "confirmed", start, end)
    income = sum(t["amount"] for t in rows if t["kind"] == "income")
    expense = sum(t["amount"] for t in rows if t["kind"] == "expense")
    months: dict[str, dict[str, int]] = defaultdict(lambda: {"income": 0, "expense": 0})
    cats: dict[tuple[str, str], int] = defaultdict(int)
    prods: dict[str, dict] = {}
    names = {p["id"]: p for p in ledger.products(b["id"], active_only=False)}
    sales = [t for t in rows if t["kind"] == "income"]
    for t in rows:
        months[t["date"][:7]][t["kind"]] += t["amount"]
        cats[(t["kind"], t["category"] or "uncategorised")] += t["amount"]
        if t["product_id"] and t["kind"] == "income":
            p = prods.setdefault(t["product_id"], {"name": names.get(t["product_id"], {}).get("name", "?"),
                                                   "revenue": 0, "units": 0.0, "cost": None})
            p["revenue"] += t["amount"]
            p["units"] += t["quantity"] or 0
    for pid, p in prods.items():
        uc = names.get(pid, {}).get("unit_cost")
        p["cost"] = round(uc * p["units"]) if uc is not None else None
        p["gross_margin"] = p["revenue"] - p["cost"] if p["cost"] is not None else None
    inventory = [p for p in names.values() if p["active"] and p["track_stock"]]
    inv_value = sum(round(p["stock"] * p["unit_cost"]) for p in inventory if p["unit_cost"] is not None and p["stock"] > 0)
    unknown_cost = [p["name"] for p in inventory if p["unit_cost"] is None and p["stock"] > 0]
    pending = ledger.store.query("SELECT COUNT(*) AS n FROM biz_transactions WHERE business_id=? AND status='pending'",
                                 (b["id"],))[0]["n"]
    dates = sorted(t["date"] for t in rows)
    return {
        "business": b["name"], "currency": cur, "label": label or "all time", "start": start, "end": end,
        "rows": len(rows), "first": dates[0] if dates else None, "last": dates[-1] if dates else None,
        "income": income, "expense": expense, "profit": income - expense,
        "margin_pct": round(100 * (income - expense) / income, 1) if income else None,
        "sales_count": len(sales), "avg_sale": round(income / len(sales)) if sales else None,
        "months": [{"month": k, **v, "profit": v["income"] - v["expense"]} for k, v in sorted(months.items())],
        "categories": [{"kind": k, "category": c, "amount": a} for (k, c), a in
                       sorted(cats.items(), key=lambda x: -x[1])],
        "products": sorted(prods.values(), key=lambda p: -p["revenue"]),
        "inventory_value": inv_value, "inventory_unknown_cost": unknown_cost,
        "low_stock": [p["name"] for p in ledger.low_stock(b["id"])], "pending": pending,
    }


def change(now: int, before: int) -> float | None:
    return round(100 * (now - before) / abs(before), 1) if before else None


def report_text(s: dict, previous: dict | None = None) -> str:
    """Deterministic report: only computed figures, with coverage stated."""
    c = s["currency"]
    if not s["rows"]:
        return (f"{s['business']}, {s['label']}: no confirmed transactions recorded, so there is nothing to report. "
                + (f"{s['pending']} proposed transaction(s) await your approval." if s["pending"] else
                   "Add income and expenses, or import a bank/marketplace CSV."))
    lines = [f"{s['business']}, {s['label']} ({s['rows']} confirmed transaction(s), {s['first']} to {s['last']}):",
             f"- Income {fmt(s['income'], c)}, expenses {fmt(s['expense'], c)}, profit {fmt(s['profit'], c)}"
             + (f" (margin {s['margin_pct']}%)" if s["margin_pct"] is not None else "")]
    if previous and previous["rows"]:
        parts = []
        for k in ("income", "expense", "profit"):
            ch = change(s[k], previous[k])
            if ch is not None:
                parts.append(f"{k} {ch:+.1f}%")
        if parts:
            lines.append(f"- Compared with {previous['label']}: " + ", ".join(parts))
    if s["sales_count"]:
        lines.append(f"- {s['sales_count']} sale(s), average {fmt(s['avg_sale'], c)}")
    top_exp = [x for x in s["categories"] if x["kind"] == "expense"][:3]
    if top_exp:
        lines.append("- Largest expenses: " + ", ".join(f"{x['category']} {fmt(x['amount'], c)}" for x in top_exp))
    top_inc = [x for x in s["categories"] if x["kind"] == "income"][:3]
    if top_inc:
        lines.append("- Income sources: " + ", ".join(f"{x['category']} {fmt(x['amount'], c)}" for x in top_inc))
    if s["products"]:
        lines.append("- Top products: " + ", ".join(
            f"{p['name']} {fmt(p['revenue'], c)} ({p['units']:g} sold)" for p in s["products"][:3]))
    if s["low_stock"]:
        lines.append("- Low stock: " + ", ".join(s["low_stock"][:6]))
    if s["pending"]:
        lines.append(f"- {s['pending']} proposed transaction(s) are not counted until you approve them")
    return "\n".join(lines)


# -- checking AI commentary ---------------------------------------------------------------------------

def figures(*summaries: dict) -> set[str]:
    """Every number a correct commentary could mention, in normalised form."""
    out: set[str] = set()

    def add_money(minor, cur):
        if minor is None:
            return
        d = from_minor(abs(minor), cur)
        n = decimals(cur)
        out.add(_norm(f"{d:.{n}f}"))
        out.add(_norm(f"{d:.0f}"))
        if d >= 1000:                         # "12.5k", "1.2 lakh" style roundings
            out.add(_norm(f"{d / 1000:.1f}"))
            out.add(_norm(f"{d / 1000:.0f}"))
        if d >= 100000:
            out.add(_norm(f"{d / 100000:.1f}"))
            out.add(_norm(f"{d / 1000000:.1f}"))
    for s in summaries:
        if not s:
            continue
        c = s["currency"]
        for k in ("income", "expense", "profit", "avg_sale", "inventory_value"):
            add_money(s.get(k), c)
        for m in s["months"]:
            for k in ("income", "expense", "profit"):
                add_money(m[k], c)
            out.add(_norm(m["month"][:4]))
            out.add(_norm(str(int(m["month"][5:7]))))
        for x in s["categories"]:
            add_money(x["amount"], c)
        for p in s["products"]:
            add_money(p["revenue"], c)
            out.add(_norm(f"{p['units']:g}"))
        for k in ("rows", "sales_count", "pending", "margin_pct"):
            if s.get(k) is not None:
                out.add(_norm(str(s[k])))
        for k in ("first", "last", "start", "end"):
            if s.get(k):
                out |= {_norm(x) for x in re.findall(r"\d+", s[k])}
    if len(summaries) == 2 and summaries[0] and summaries[1]:
        for k in ("income", "expense", "profit"):
            ch = change(summaries[0][k], summaries[1][k])
            if ch is not None:
                out |= {_norm(f"{abs(ch):.1f}"), _norm(f"{abs(ch):.0f}")}
    return out


def _norm(num: str) -> str:
    n = num.replace(",", "").lstrip("+-")
    if "." in n:
        n = n.rstrip("0").rstrip(".")
    return n or "0"


def unsupported_numbers(text: str, allowed: set[str]) -> list[str]:
    bad = []
    for m in re.finditer(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?", text or ""):
        tok = m.group(0)
        if _norm(tok) not in allowed and not (len(_norm(tok)) == 1 and _norm(tok) in "0123456789"):
            bad.append(tok)
    return bad


_NUM = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?")


def unsupported_in_reply(reply: str, sources: list[str]) -> list[str]:
    """Numbers in an agent's reply that appear in none of the sources (the user's words, tool results). Used to
    flag figures the model made up; the usual roundings of source numbers (k, lakh, whole numbers) are accepted."""
    allowed: set[str] = set()
    for src in sources:
        for tok in _NUM.findall(src or ""):
            n = _norm(tok)
            allowed.add(n)
            try:
                v = abs(float(n))
            except ValueError:
                continue
            allowed |= {_norm(f"{v:.0f}"), _norm(f"{v:.1f}")}
            if v >= 1000:
                allowed |= {_norm(f"{v / 1000:.1f}"), _norm(f"{v / 1000:.0f}")}
            if v >= 100000:
                allowed |= {_norm(f"{v / 100000:.1f}"), _norm(f"{v / 100000:.2f}"), _norm(f"{v / 1000000:.1f}")}
    bad = []
    for tok in _NUM.findall(reply or ""):
        n = _norm(tok)
        if n not in allowed and not (len(n) == 1 and n.isdigit()) and tok not in bad:
            bad.append(tok)
    return bad


COMMENT_SYSTEM = ("You are JARVIS's business analyst. You get a business report computed from the user's own ledger. "
                  "Write 2-4 sentences of commentary: what stands out and one practical next step. Use ONLY numbers "
                  "that appear in the report, written the same way; never estimate, invent or extrapolate figures. "
                  "If the data is thin, say so.")


def commentary(provider, report: str, allowed: set[str]) -> tuple[str, str]:
    """(text, status). status: 'checked' | 'rejected: ...' | 'no AI'."""
    if provider is None:
        return "", "no AI"
    text = provider.complete(COMMENT_SYSTEM, report, "simple").strip()
    bad = unsupported_numbers(text, allowed)
    if bad:
        return "", f"rejected: it contained figures not in the ledger ({', '.join(bad[:5])})"
    return text, "checked"


def money_str(minor: int, cur: str) -> str:
    return str(Decimal(minor).scaleb(-decimals(cur)))
