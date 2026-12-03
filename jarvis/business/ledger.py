"""The business ledger: businesses, transactions, products and stock.

Statuses: 'confirmed' (entered by the user, imported by the user, or approved by the user), 'pending' (proposed by
an agent; never counted in any figure until approved), 'void' (cancelled; kept for the audit trail, never deleted).
Amounts are integers in minor units of the business's currency.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from jarvis.business.money import MoneyError, default_currency, fmt, parse_amount, parse_date

SCHEMA = """
CREATE TABLE IF NOT EXISTS biz_businesses (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, currency TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS biz_transactions (
    id TEXT PRIMARY KEY, business_id TEXT NOT NULL, date TEXT NOT NULL, kind TEXT NOT NULL,  -- income | expense
    amount INTEGER NOT NULL,                     -- minor units, always positive (kind gives the direction)
    category TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', counterparty TEXT NOT NULL DEFAULT '',
    product_id TEXT, quantity REAL, source TEXT NOT NULL, status TEXT NOT NULL, dedupe TEXT,
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_biz_tx ON biz_transactions(business_id, status, date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_biz_dedupe ON biz_transactions(business_id, dedupe) WHERE dedupe IS NOT NULL;
CREATE TABLE IF NOT EXISTS biz_products (
    id TEXT PRIMARY KEY, business_id TEXT NOT NULL, sku TEXT NOT NULL DEFAULT '', name TEXT NOT NULL,
    unit_cost INTEGER, price INTEGER, stock REAL NOT NULL DEFAULT 0, reorder_level REAL NOT NULL DEFAULT 0,
    track_stock INTEGER NOT NULL DEFAULT 1, active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS biz_stock_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id TEXT NOT NULL, delta REAL NOT NULL, reason TEXT NOT NULL,
    transaction_id TEXT, date TEXT NOT NULL, created REAL NOT NULL
);
"""

KINDS = ("income", "expense")
_HEADERS = {
    "date": ["date", "txn date", "transaction date", "value date", "posting date", "order date", "booking date"],
    "description": ["description", "narration", "details", "particulars", "memo", "remarks", "item", "title", "name"],
    "amount": ["amount", "amt", "value", "total", "net amount", "transaction amount"],
    "debit": ["debit", "withdrawal", "withdrawal amt", "withdrawal amount", "dr", "money out", "paid out"],
    "credit": ["credit", "deposit", "deposit amt", "deposit amount", "cr", "money in", "paid in"],
    "type": ["type", "dr/cr", "cr/dr", "transaction type", "direction"],
    "category": ["category", "class", "account", "head"],
    "counterparty": ["counterparty", "payee", "party", "customer", "vendor", "merchant", "beneficiary"],
}


class LedgerError(ValueError):
    pass


def _norm(h: str) -> str:
    return re.sub(r"[^a-z/ ]", "", (h or "").lower().replace("_", " ")).strip()


class Ledger:
    def __init__(self, store):
        self.store = store
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                store.execute(stmt)

    # -- businesses -------------------------------------------------------------------------------
    def businesses(self) -> list[dict]:
        return self.store.query("SELECT * FROM biz_businesses ORDER BY created")

    def add_business(self, name: str, currency: str | None = None, notes: str = "") -> str:
        name = (name or "").strip()
        if not name:
            raise LedgerError("a business needs a name")
        cur = (currency or default_currency()).upper()
        if not re.fullmatch(r"[A-Z]{3}", cur):
            raise LedgerError(f"currency must be a 3-letter code like INR or USD, not {currency!r}")
        if self.store.query("SELECT 1 FROM biz_businesses WHERE lower(name)=lower(?)", (name,)):
            raise LedgerError(f"there is already a business called {name!r}")
        bid = uuid.uuid4().hex[:8]
        self.store.execute("INSERT INTO biz_businesses(id, name, currency, notes, created) VALUES (?,?,?,?,?)",
                           (bid, name, cur, notes, time.time()))
        return bid

    def update_business(self, bid: str, name: str | None = None, currency: str | None = None) -> None:
        b = self.business(bid)
        if currency and currency.upper() != b["currency"]:
            n = self.store.query("SELECT COUNT(*) AS n FROM biz_transactions WHERE business_id=? AND status!='void'",
                                 (bid,))[0]["n"]
            if n:
                raise LedgerError(f"{b['name']} already has {n} transaction(s) in {b['currency']}; amounts are not "
                                  "converted, so the currency can only change while the ledger is empty")
            self.store.execute("UPDATE biz_businesses SET currency=? WHERE id=?", (currency.upper(), bid))
        if name:
            self.store.execute("UPDATE biz_businesses SET name=? WHERE id=?", (name.strip(), bid))

    def business(self, ref: str | None = None) -> dict:
        """By id or name; with no ref, the only/first business (created on first use)."""
        rows = self.businesses()
        if not ref:
            if not rows:
                self.add_business("My business")
                rows = self.businesses()
            return rows[0]
        def key(s: str) -> str:            # 'My_Business', 'myBusiness', 'the my-business' -> 'mybusiness'
            return re.sub(r"[^a-z0-9]", "", re.sub(r"^the\s+", "", str(s).strip().lower()))
        for b in rows:
            if b["id"] == ref or key(b["name"]) == key(ref):
                return b
        if len(rows) == 1 and key(ref) in ("mybusiness", "business", "default", "main", "myshop", "shop", "mycompany"):
            return rows[0]                 # agents often name the only business generically
        raise LedgerError(f"no business called {ref!r}" + (f" (you have: {', '.join(b['name'] for b in rows)})"
                                                           if rows else ""))

    # -- transactions -----------------------------------------------------------------------------
    def add(self, kind: str, amount: str | int, date: str | dt.date = "", category: str = "",
            description: str = "", counterparty: str = "", business: str | None = None, product: str | None = None,
            quantity: float | None = None, source: str = "user", status: str = "confirmed",
            dedupe: str | None = None) -> str:
        kind = kind.lower().strip()
        if kind not in KINDS:
            raise LedgerError("kind must be income or expense")
        if status not in ("confirmed", "pending"):
            raise LedgerError("new transactions are confirmed (yours) or pending (proposed)")
        b = self.business(business)
        minor = amount if isinstance(amount, int) else parse_amount(str(amount), b["currency"])
        if minor <= 0:
            raise LedgerError("the amount must be positive (use kind=expense for money going out)")
        d = date if isinstance(date, dt.date) else parse_date(str(date or "today"))
        if d > dt.date.today() + dt.timedelta(days=1):
            raise LedgerError(f"{d} is in the future; record transactions when they happen")
        pid = None
        if product:
            pid = self.product(product, b["id"])["id"]
            if quantity is None or quantity <= 0:
                raise LedgerError("give the quantity sold or bought for a product")
        tid = uuid.uuid4().hex[:10]
        now = time.time()
        try:
            self.store.execute(
                "INSERT INTO biz_transactions(id, business_id, date, kind, amount, category, description, counterparty,"
                " product_id, quantity, source, status, dedupe, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, b["id"], d.isoformat(), kind, minor, category.strip()[:60].lower(), description.strip()[:300],
                 counterparty.strip()[:120], pid, quantity, source, status, dedupe, now, now))
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise LedgerError("this transaction is already in the ledger (duplicate)") from e
            raise
        if status == "confirmed" and pid:
            self._move_stock(tid)
        return tid

    def similar(self, kind: str, minor: int, date: dt.date, business: str | None = None, days: int = 3,
                exclude: str | None = None) -> list[dict]:
        """Non-void transactions of the same kind and amount within +-days: likely the same transaction."""
        b = self.business(business)
        return [t for t in self.store.query(
            "SELECT * FROM biz_transactions WHERE business_id=? AND kind=? AND amount=? AND status!='void' AND "
            "date BETWEEN ? AND ?", (b["id"], kind, minor, (date - dt.timedelta(days=days)).isoformat(),
                                     (date + dt.timedelta(days=days)).isoformat())) if t["id"] != exclude]

    def get(self, tid: str) -> dict | None:
        rows = self.store.query("SELECT * FROM biz_transactions WHERE id=?", (tid,))
        return rows[0] if rows else None

    def approve(self, tid: str) -> dict:
        t = self.get(tid)
        if not t or t["status"] != "pending":
            raise LedgerError(f"no pending transaction {tid}")
        self.store.execute("UPDATE biz_transactions SET status='confirmed', updated=? WHERE id=?", (time.time(), tid))
        if t["product_id"]:
            self._move_stock(tid)
        return self.get(tid)

    def void(self, tid: str, reason: str = "") -> dict:
        """Cancel a transaction. It stays in the ledger (marked void) so the history is complete."""
        t = self.get(tid)
        if not t or t["status"] == "void":
            raise LedgerError(f"no active transaction {tid}")
        if t["status"] == "confirmed" and t["product_id"]:
            self._move_stock(tid, reverse=True)
        note = f" [void: {reason}]" if reason else " [void]"
        self.store.execute("UPDATE biz_transactions SET status='void', description=description || ?, updated=? "
                           "WHERE id=?", (note[:120], time.time(), tid))
        return self.get(tid)

    def transactions(self, business: str | None = None, status: str | None = "confirmed", start: str = "",
                     end: str = "", kind: str = "", limit: int = 5000) -> list[dict]:
        b = self.business(business)
        sql, args = "SELECT * FROM biz_transactions WHERE business_id=?", [b["id"]]
        if status:
            sql += " AND status=?"
            args.append(status)
        if start:
            sql += " AND date>=?"
            args.append(start)
        if end:
            sql += " AND date<=?"
            args.append(end)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        return self.store.query(sql + " ORDER BY date DESC, created DESC LIMIT ?", (*args, limit))

    def describe(self, t: dict, currency: str) -> str:
        sign = "+" if t["kind"] == "income" else "-"
        extra = f" ({t['category']})" if t["category"] else ""
        return f"{t['date']} {sign}{fmt(t['amount'], currency)} {t['description'] or t['counterparty']}{extra}"

    # -- products and stock -----------------------------------------------------------------------
    def add_product(self, name: str, business: str | None = None, sku: str = "", unit_cost: str | int | None = None,
                    price: str | int | None = None, stock: float = 0, reorder_level: float = 0,
                    track_stock: bool = True) -> str:
        b = self.business(business)
        cur = b["currency"]

        def m(v):
            return None if v in (None, "") else (v if isinstance(v, int) else parse_amount(str(v), cur))
        if self.store.query("SELECT 1 FROM biz_products WHERE business_id=? AND (lower(name)=lower(?) OR "
                            "(sku!='' AND sku=?))", (b["id"], name.strip(), sku.strip())):
            raise LedgerError(f"there is already a product {name!r}" + (f" or SKU {sku!r}" if sku else ""))
        pid = uuid.uuid4().hex[:8]
        now = time.time()
        self.store.execute("INSERT INTO biz_products(id, business_id, sku, name, unit_cost, price, stock, reorder_level,"
                           " track_stock, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (pid, b["id"], sku.strip(), name.strip(), m(unit_cost), m(price), float(stock),
                            float(reorder_level), int(track_stock), now, now))
        if stock:
            self.store.execute("INSERT INTO biz_stock_moves(product_id, delta, reason, date, created) VALUES "
                               "(?,?,?,?,?)", (pid, float(stock), "opening stock", dt.date.today().isoformat(), now))
        return pid

    def products(self, business: str | None = None, active_only: bool = True) -> list[dict]:
        b = self.business(business)
        return self.store.query("SELECT * FROM biz_products WHERE business_id=?" + (" AND active=1" if active_only
                                                                                     else "") + " ORDER BY name",
                                (b["id"],))

    def product(self, ref: str, business_id: str | None = None) -> dict:
        bid = business_id or self.business()["id"]
        rows = self.store.query("SELECT * FROM biz_products WHERE business_id=? AND (id=? OR lower(sku)=lower(?) OR "
                                "lower(name)=lower(?))", (bid, ref, ref, ref))
        if not rows:
            rows = self.store.query("SELECT * FROM biz_products WHERE business_id=? AND lower(name) LIKE ?",
                                    (bid, f"%{str(ref).lower()}%"))
        if not rows and re.search(r"[a-z]s$", str(ref), re.I):       # "3 mugs" -> "Mug"
            single = re.sub(r"(?:es|s)$", "", str(ref), flags=re.I) if re.search(r"(?:ss|x|ch|sh)es$", str(ref), re.I) \
                else str(ref)[:-1]
            rows = self.store.query("SELECT * FROM biz_products WHERE business_id=? AND (lower(name)=lower(?) OR "
                                    "lower(name) LIKE ?)", (bid, single, f"%{single.lower()}%"))
        if len(rows) != 1:
            raise LedgerError(f"no single product matches {ref!r}" + (f" ({len(rows)} match)" if rows else ""))
        return rows[0]

    def update_product(self, pid: str, **fields: Any) -> None:
        p = self.store.query("SELECT * FROM biz_products WHERE id=?", (pid,))
        if not p:
            raise LedgerError(f"no product {pid}")
        cur = self.store.query("SELECT currency FROM biz_businesses WHERE id=?", (p[0]["business_id"],))[0]["currency"]
        cols, vals = [], []
        for k, v in fields.items():
            if k not in ("name", "sku", "unit_cost", "price", "reorder_level", "track_stock", "active"):
                raise LedgerError(f"can't change {k} here (stock changes go through adjust_stock)")
            if k in ("unit_cost", "price") and v not in (None, "") and not isinstance(v, int):
                v = parse_amount(str(v), cur)
            cols.append(f"{k}=?")
            vals.append(v)
        if cols:
            self.store.execute(f"UPDATE biz_products SET {', '.join(cols)}, updated=? WHERE id=?",
                               (*vals, time.time(), pid))

    def adjust_stock(self, pid: str, delta: float, reason: str) -> float:
        if not reason.strip():
            raise LedgerError("say why the stock changes (count, damage, return ...)")
        self.store.execute("UPDATE biz_products SET stock=stock+?, updated=? WHERE id=?", (float(delta), time.time(), pid))
        self.store.execute("INSERT INTO biz_stock_moves(product_id, delta, reason, date, created) VALUES (?,?,?,?,?)",
                           (pid, float(delta), reason.strip()[:120], dt.date.today().isoformat(), time.time()))
        return self.store.query("SELECT stock FROM biz_products WHERE id=?", (pid,))[0]["stock"]

    def _move_stock(self, tid: str, reverse: bool = False) -> None:
        t = self.get(tid)
        p = self.store.query("SELECT * FROM biz_products WHERE id=?", (t["product_id"],))
        if not p or not p[0]["track_stock"] or not t["quantity"]:
            return
        delta = -t["quantity"] if t["kind"] == "income" else t["quantity"]     # a sale removes, a purchase adds
        delta = -delta if reverse else delta
        self.store.execute("UPDATE biz_products SET stock=stock+?, updated=? WHERE id=?",
                           (delta, time.time(), t["product_id"]))
        self.store.execute("INSERT INTO biz_stock_moves(product_id, delta, reason, transaction_id, date, created) "
                           "VALUES (?,?,?,?,?,?)", (t["product_id"], delta, ("void of " if reverse else "")
                                                    + ("sale" if t["kind"] == "income" else "purchase"), tid,
                                                    t["date"], time.time()))

    def low_stock(self, business: str | None = None) -> list[dict]:
        return [p for p in self.products(business) if p["track_stock"] and p["stock"] <= p["reorder_level"]]

    def stock_moves(self, pid: str, limit: int = 50) -> list[dict]:
        return self.store.query("SELECT * FROM biz_stock_moves WHERE product_id=? ORDER BY id DESC LIMIT ?",
                                (pid, limit))

    # -- CSV import ---------------------------------------------------------------------------------
    def preview_csv(self, path: str | Path, business: str | None = None, day_first: bool | None = None,
                    mapping: dict | None = None) -> dict:
        """Parse a bank/marketplace CSV export WITHOUT saving: {mapping, rows, errors, duplicates, day_first}."""
        b = self.business(business)
        raw = Path(path).read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        # bank exports often have a few title lines before the header row
        start = next((i for i, ln in enumerate(lines[:30]) if sum(1 for c in csv.reader([ln]).__next__()
                                                                   if _norm(c) in sum(_HEADERS.values(), [])) >= 2), 0)
        try:
            dialect = csv.Sniffer().sniff("\n".join(lines[start:start + 20]), delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        reader = list(csv.reader(io.StringIO("\n".join(lines[start:])), dialect))
        if not reader:
            raise LedgerError("the file is empty")
        header = [_norm(h) for h in reader[0]]
        mp = dict(mapping or {})
        for field, names in _HEADERS.items():
            if field not in mp:
                for i, h in enumerate(header):
                    if h in names and i not in mp.values():
                        mp[field] = i
                        break
        if "date" not in mp or not ({"amount"} <= set(mp) or {"debit", "credit"} & set(mp)):
            raise LedgerError(f"couldn't find date and amount columns in: {reader[0]}. Map them by hand.")
        body = [r for r in reader[1:] if any(c.strip() for c in r)]
        if day_first is None:   # decide from the data: any first number > 12 means day/month
            firsts = [re.match(r"\s*(\d{1,2})[/.\-](\d{1,2})[/.\-]", r[mp["date"]]) for r in body
                      if len(r) > mp["date"]]
            if any(m and int(m.group(1)) > 12 for m in firsts):
                day_first = True
            elif any(m and int(m.group(2)) > 12 for m in firsts):
                day_first = False
        rows, errors = [], []

        def cell(r, f):
            i = mp.get(f)
            return r[i].strip() if i is not None and i < len(r) else ""
        for n, r in enumerate(body, start=start + 2):
            try:
                d = parse_date(cell(r, "date"), day_first)
                if "amount" in mp and cell(r, "amount"):
                    minor = parse_amount(cell(r, "amount").replace(" ", ""), b["currency"])
                    t = cell(r, "type").lower()
                    if t in ("dr", "debit", "d", "withdrawal", "expense", "out"):
                        minor = -abs(minor)
                    elif t in ("cr", "credit", "c", "deposit", "income", "in"):
                        minor = abs(minor)
                else:
                    dr, cr = cell(r, "debit"), cell(r, "credit")
                    minor = (parse_amount(cr, b["currency"]) if cr and cr not in ("0", "0.00", "-") else
                             -parse_amount(dr, b["currency"]) if dr and dr not in ("0", "0.00", "-") else 0)
                if minor == 0:
                    errors.append(f"line {n}: zero amount, skipped")
                    continue
                desc = cell(r, "description")
                key = hashlib.sha1(f"{d}|{minor}|{desc.lower()}|{cell(r, 'counterparty').lower()}".encode()).hexdigest()
                rows.append({"line": n, "date": d.isoformat(), "kind": "income" if minor > 0 else "expense",
                             "amount": abs(minor), "description": desc, "category": cell(r, "category"),
                             "counterparty": cell(r, "counterparty"), "dedupe": key})
            except (MoneyError, ValueError) as e:
                errors.append(f"line {n}: {e}")
        existing = {x["dedupe"] for x in self.store.query(
            "SELECT dedupe FROM biz_transactions WHERE business_id=? AND dedupe IS NOT NULL", (b["id"],))}
        # two identical rows in one statement (same day, amount and text) are two real transactions: number them,
        # so re-importing the same or an overlapping export skips both, while the first import keeps both
        occurrence: dict[str, int] = {}
        dups = 0
        for row in rows:
            n = occurrence[row["dedupe"]] = occurrence.get(row["dedupe"], 0) + 1
            if n > 1:
                row["dedupe"] = f"{row['dedupe']}#{n}"
            row["duplicate"] = row["dedupe"] in existing
            dups += row["duplicate"]
        names = {v: k for k, v in mp.items()}
        return {"business": b["name"], "currency": b["currency"], "header": reader[0],
                "mapping": {names[i]: reader[0][i] for i in sorted(names)}, "rows": rows, "errors": errors,
                "duplicates": dups, "day_first": day_first, "file": str(path)}

    def import_rows(self, preview: dict, business: str | None = None) -> tuple[int, int]:
        """Save the previewed rows (the user has looked at the preview). Duplicates are skipped."""
        added = skipped = 0
        src = f"import:{Path(preview['file']).name}"
        for r in preview["rows"]:
            if r["duplicate"]:
                skipped += 1
                continue
            try:
                self.add(r["kind"], r["amount"], dt.date.fromisoformat(r["date"]), r["category"], r["description"],
                         r["counterparty"], business, source=src, dedupe=r["dedupe"])
                added += 1
            except LedgerError:
                skipped += 1
        return added, skipped

    def export_csv(self, path: str | Path, business: str | None = None) -> int:
        b = self.business(business)
        rows = self.transactions(b["id"], status=None)
        from jarvis.business.money import from_minor

        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", "date", "kind", "amount", "currency", "category", "description", "counterparty",
                        "product_id", "quantity", "source", "status"])
            for t in reversed(rows):
                w.writerow([t["id"], t["date"], t["kind"], str(from_minor(t["amount"], b["currency"])), b["currency"],
                            t["category"], t["description"], t["counterparty"], t["product_id"] or "",
                            t["quantity"] or "", t["source"], t["status"]])
        return len(rows)


def as_json(x: Any) -> str:
    return json.dumps(x, default=str)
