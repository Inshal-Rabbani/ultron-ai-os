"""Paper trading (spec stage D/E): simulated accounts that fill orders at live public prices, with risk limits, a
kill switch, a journal of every order and decision, strategy bots, price alerts and performance reports.

No real money moves: there is no broker connection. Safeguards from the spec, enforced here for every order,
whoever places it:
* long-only, never more than the cash in the account (no borrowing, no shorting);
* position, order-count and open-position limits; daily and total loss limits that halt the account;
* a global emergency trading shutdown (also triggered by JARVIS's emergency stop); only the user can resume;
* orders are refused when the price is stale or inconsistent with recent bars, and bots pause when data is unreliable;
* position size is based on the smaller of current equity and starting capital, so risk never grows to recover losses;
* limits can be changed only by the user (agents can't change or loosen them);
* every order, rejection, decision and halt is journaled.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
import uuid
from typing import Callable

from jarvis.trading.data import DataError, INTERVALS, MarketData, TradingDB, fmt_ts, norm_symbol, quality, quote_of

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, currency TEXT NOT NULL, start_cash REAL NOT NULL,
    cash REAL NOT NULL, limits TEXT NOT NULL, halted INTEGER NOT NULL DEFAULT 0, halt_reason TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_positions (
    account_id TEXT NOT NULL, symbol TEXT NOT NULL, qty REAL NOT NULL, avg_price REAL NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY (account_id, symbol)
);
CREATE TABLE IF NOT EXISTS paper_orders (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, ts REAL NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    qty REAL NOT NULL, price REAL, fee REAL NOT NULL DEFAULT 0, realized REAL, status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, price_source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, account_id TEXT, kind TEXT NOT NULL, symbol TEXT,
    text TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS equity (account_id TEXT NOT NULL, ts REAL NOT NULL, equity REAL NOT NULL, priced TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_equity ON equity(account_id, ts);
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, symbol TEXT NOT NULL, interval TEXT NOT NULL, strategy TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}', allocation REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT '', last_bar INTEGER, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, op TEXT NOT NULL, price REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '', created REAL NOT NULL, triggered REAL
);
"""

DEFAULT_LIMITS = {
    "max_position_pct": 25.0,      # of risk capital, per symbol
    "max_open_positions": 5,
    "max_orders_per_day": 20,
    "daily_loss_pct": 3.0,         # halt when equity falls this much below the day's starting equity
    "total_loss_pct": 15.0,        # halt when equity falls this much below the starting cash
    "fee_bps": 10.0, "slippage_bps": 5.0,
    "max_price_age_s": 120,        # a fill needs a price this fresh
    "max_price_deviation_pct": 15.0,   # vs the last stored bar close (bad tick / broken feed guard)
}
LIMIT_RANGES = {"max_position_pct": (1, 100), "max_open_positions": (1, 50), "max_orders_per_day": (1, 500),
                "daily_loss_pct": (0.5, 50), "total_loss_pct": (1, 90), "fee_bps": (0, 200), "slippage_bps": (0, 500),
                "max_price_age_s": (5, 3600), "max_price_deviation_pct": (1, 50)}
SIM_NOTE = "Paper trading: simulated orders and fills, no real money."


class TradingHalted(RuntimeError):
    pass


class PaperBroker:
    def __init__(self, db: TradingDB, market: MarketData, price_fn: Callable[[str], dict] | None = None,
                 audit: Callable[..., None] | None = None, notify: Callable[[str, str], None] | None = None):
        self.db = db
        self.db.script(SCHEMA)
        self.market = market
        self.price_fn = price_fn or market.latest_price
        self._audit = audit or (lambda *a, **k: None)
        self._notify = notify or (lambda title, text: None)
        self._lock = threading.RLock()

    # -- journal ------------------------------------------------------------------------------------
    def log(self, kind: str, text: str, account: str | None = None, symbol: str | None = None,
            data: dict | None = None, source: str = "") -> None:
        self.db.execute("INSERT INTO journal(ts, account_id, kind, symbol, text, data, source) VALUES (?,?,?,?,?,?,?)",
                        (time.time(), account, kind, symbol, text, json.dumps(data or {}, default=str), source))

    def journal(self, account: str | None = None, limit: int = 200, kind: str = "") -> list[dict]:
        sql, args = "SELECT * FROM journal WHERE 1=1", []
        if account:
            sql += " AND (account_id=? OR account_id IS NULL)"
            args.append(account)
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        return self.db.query(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))

    # -- global kill switch -------------------------------------------------------------------------
    def halted(self) -> str:
        r = self.db.query("SELECT value FROM lab_settings WHERE key='halt'")
        return r[0]["value"] if r else ""

    def halt_all(self, reason: str, source: str = "user") -> None:
        """Emergency trading shutdown: every account stops placing orders and every bot is paused. Anyone (the user,
        an agent, JARVIS's emergency stop) may halt; only the user can resume."""
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO lab_settings(key, value) VALUES ('halt', ?)",
                            (reason or "halted",))
            self.db.execute("UPDATE bots SET enabled=0, status=? WHERE enabled=1", (f"paused: {reason}",))
        self.log("halt", f"Emergency trading shutdown: {reason}", source=source)
        self._audit(source, "trading.halt_all", "", reason)
        self._notify("Trading halted", reason)

    def resume_all(self, source: str) -> None:
        if source != "user":
            raise PermissionError("only the user can resume trading")
        self.db.execute("DELETE FROM lab_settings WHERE key='halt'")
        self.log("halt", "Trading resumed by the user (bots stay paused until you re-enable them)", source="user")
        self._audit("user", "trading.resume_all", "", "")

    # -- accounts ------------------------------------------------------------------------------------
    def create_account(self, name: str, currency: str = "USDT", cash: float = 10000.0,
                       limits: dict | None = None) -> str:
        if not cash > 0:
            raise ValueError("starting cash must be positive")
        lim = dict(DEFAULT_LIMITS)
        lim.update(self._check_limits(limits or {}))
        aid = uuid.uuid4().hex[:8]
        try:
            self.db.execute("INSERT INTO paper_accounts(id, name, currency, start_cash, cash, limits, created) VALUES "
                            "(?,?,?,?,?,?,?)", (aid, name.strip(), currency.upper(), float(cash), float(cash),
                                                json.dumps(lim), time.time()))
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise ValueError(f"there is already an account called {name!r}") from e
            raise
        self.db.execute("INSERT INTO equity(account_id, ts, equity, priced) VALUES (?,?,?,?)",
                        (aid, time.time(), float(cash), "cash"))
        self.log("account", f"Paper account {name} created with {cash:,.2f} {currency.upper()}", aid, source="user")
        return aid

    def accounts(self) -> list[dict]:
        return [self._acc(r) for r in self.db.query("SELECT * FROM paper_accounts ORDER BY created")]

    def account(self, ref: str | None = None) -> dict:
        rows = self.accounts()
        if not rows:
            self.create_account("Paper")
            rows = self.accounts()
        if not ref:
            return rows[0]
        for a in rows:
            if a["id"] == ref or a["name"].lower() == str(ref).lower():
                return a
        raise ValueError(f"no paper account {ref!r} (accounts: {', '.join(a['name'] for a in rows)})")

    @staticmethod
    def _acc(r: dict) -> dict:
        r = dict(r)
        r["limits"] = {**DEFAULT_LIMITS, **json.loads(r["limits"] or "{}")}
        return r

    @staticmethod
    def _check_limits(values: dict) -> dict:
        out = {}
        for k, v in values.items():
            if k not in LIMIT_RANGES:
                raise ValueError(f"unknown limit {k!r} (limits: {', '.join(LIMIT_RANGES)})")
            lo, hi = LIMIT_RANGES[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
            out[k] = int(v) if k in ("max_open_positions", "max_orders_per_day", "max_price_age_s") else v
        return out

    def set_limits(self, account: str, values: dict, source: str) -> dict:
        """User only. Agents can't change limits, so they can never loosen them."""
        if source != "user":
            raise PermissionError("only the user can change risk limits")
        a = self.account(account)
        lim = {**a["limits"], **self._check_limits(values)}
        self.db.execute("UPDATE paper_accounts SET limits=? WHERE id=?", (json.dumps(lim), a["id"]))
        self.log("risk", "Limits changed: " + ", ".join(f"{k}={v}" for k, v in values.items()), a["id"], source="user")
        self._audit("user", "trading.set_limits", a["id"], values)
        return lim

    def resume_account(self, account: str, source: str) -> None:
        if source != "user":
            raise PermissionError("only the user can resume a halted account")
        a = self.account(account)
        self.db.execute("UPDATE paper_accounts SET halted=0, halt_reason='' WHERE id=?", (a["id"],))
        self.log("halt", f"Account {a['name']} resumed by the user", a["id"], source="user")
        self._audit("user", "trading.resume_account", a["id"], "")

    def _halt_account(self, a: dict, reason: str) -> None:
        self.db.execute("UPDATE paper_accounts SET halted=1, halt_reason=? WHERE id=?", (reason, a["id"]))
        self.db.execute("UPDATE bots SET enabled=0, status=? WHERE account_id=? AND enabled=1",
                        (f"paused: {reason}", a["id"]))
        self.log("halt", f"Account {a['name']} halted: {reason}", a["id"], source="risk")
        self._audit("risk", "trading.halt_account", a["id"], reason)
        self._notify("Paper trading halted", f"{a['name']}: {reason}")

    # -- positions and valuation ------------------------------------------------------------------------
    def positions(self, account: str) -> list[dict]:
        return self.db.query("SELECT * FROM paper_positions WHERE account_id=? AND qty>0 ORDER BY symbol",
                             (self.account(account)["id"],))

    def _last_close(self, symbol: str) -> dict | None:
        r = self.db.query("SELECT close, ts, interval FROM bars WHERE symbol=? ORDER BY ts DESC LIMIT 1", (symbol,))
        return r[0] if r else None

    def valuation(self, account: str, live: bool = True) -> dict:
        """Equity = cash + positions at live prices (falls back to the last stored close, marked as such)."""
        a = self.account(account)
        pos, total, notes = [], a["cash"], []
        for p in self.positions(a["id"]):
            price, src = None, ""
            if live:
                try:
                    price, src = self.price_fn(p["symbol"])["price"], "live"
                except Exception as e:  # noqa: BLE001
                    notes.append(f"{p['symbol']}: no live price ({e})")
            if price is None:
                lc = self._last_close(p["symbol"])
                price, src = (lc["close"], f"last close {fmt_ts(lc['ts'])}") if lc else (p["avg_price"], "cost")
            value = p["qty"] * price
            total += value
            pos.append({**p, "price": price, "price_source": src, "value": value,
                        "unrealized": (price - p["avg_price"]) * p["qty"]})
        return {"account": a, "cash": a["cash"], "positions": pos, "equity": total, "notes": notes,
                "return": total / a["start_cash"] - 1}

    def day_start_equity(self, account_id: str, now: float | None = None) -> float | None:
        now = now or time.time()
        day0 = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(hour=0, minute=0, second=0,
                                                                      microsecond=0).timestamp()
        r = self.db.query("SELECT equity FROM equity WHERE account_id=? AND ts<? ORDER BY ts DESC LIMIT 1",
                          (account_id, day0)) or self.db.query(
            "SELECT equity FROM equity WHERE account_id=? AND ts>=? ORDER BY ts LIMIT 1", (account_id, day0))
        return r[0]["equity"] if r else None

    def check_losses(self, account: str, live: bool = True) -> dict:
        """Mark to market, record equity, and halt the account if a loss limit is breached."""
        v = self.valuation(account, live)
        a = v["account"]
        self.db.execute("INSERT INTO equity(account_id, ts, equity, priced) VALUES (?,?,?,?)",
                        (a["id"], time.time(), v["equity"], "live" if live and not v["notes"] else "stale"))
        lim = a["limits"]
        start_day = self.day_start_equity(a["id"])
        reasons = []
        if start_day and v["equity"] < start_day * (1 - lim["daily_loss_pct"] / 100):
            reasons.append(f"daily loss limit ({lim['daily_loss_pct']:g}%) reached: equity {v['equity']:,.2f} vs "
                           f"{start_day:,.2f} at the start of the day")
        if v["equity"] < a["start_cash"] * (1 - lim["total_loss_pct"] / 100):
            reasons.append(f"total loss limit ({lim['total_loss_pct']:g}%) reached: equity {v['equity']:,.2f} vs "
                           f"{a['start_cash']:,.2f} starting cash")
        if reasons and not a["halted"]:
            self._halt_account(a, "; ".join(reasons))
        v["breaches"] = reasons
        return v

    # -- orders ----------------------------------------------------------------------------------------
    def place(self, account: str, symbol: str, side: str, qty: float | None = None, value: float | None = None,
              source: str = "user", reason: str = "") -> dict:
        """A market order filled at the live price +- slippage, after every risk check. Returns the order row
        (status 'filled' or 'rejected' with the reason). Rejections are journaled too."""
        with self._lock:
            a = self.account(account)
            symbol = norm_symbol(symbol)
            side = side.lower().strip()
            try:
                if side not in ("buy", "sell"):
                    raise ValueError("side must be buy or sell")
                g = self.halted()
                if g:
                    raise TradingHalted(f"trading is halted ({g}); only you can resume it")
                if a["halted"]:
                    raise TradingHalted(f"account {a['name']} is halted ({a['halt_reason']}); only you can resume it")
                q = quote_of(symbol)
                if q and q != a["currency"]:
                    raise ValueError(f"{symbol} is priced in {q} but account {a['name']} holds {a['currency']} "
                                     "(no currency conversion)")
                if not q:
                    raise ValueError(f"{symbol}: paper fills need a live public price (Binance spot pairs such as "
                                     f"BTC{a['currency']}); CSV-only symbols can be backtested but not paper traded")
                tick = self._fresh_price(symbol, a["limits"])
                lim = a["limits"]
                slip, fee_r = lim["slippage_bps"] / 10000, lim["fee_bps"] / 10000
                fill = tick["price"] * (1 + slip if side == "buy" else 1 - slip)
                pos = self.db.query("SELECT * FROM paper_positions WHERE account_id=? AND symbol=?", (a["id"], symbol))
                held = pos[0]["qty"] if pos else 0.0
                if qty is None:
                    if value is None:
                        raise ValueError("give a quantity or a value")
                    qty = float(value) / fill if side == "buy" else min(held, float(value) / fill)
                qty = float(qty)
                if not qty > 0:
                    raise ValueError("quantity must be positive")
                today = self.db.query("SELECT COUNT(*) AS n FROM paper_orders WHERE account_id=? AND status='filled' "
                                      "AND ts>=?", (a["id"], time.time() - 86400))[0]["n"]
                if today >= lim["max_orders_per_day"]:
                    raise ValueError(f"order limit reached ({lim['max_orders_per_day']} filled orders in 24 h)")
                notional = qty * fill
                fee = notional * fee_r
                realized = None
                if side == "buy":
                    if notional + fee > a["cash"] + 1e-9:
                        raise ValueError(f"not enough cash: {notional + fee:,.2f} needed, {a['cash']:,.2f} available "
                                         "(no borrowing)")
                    v = self.valuation(a["id"], live=False)
                    risk_capital = min(v["equity"], a["start_cash"])     # never more risk after losses
                    new_value = (held + qty) * fill
                    cap = risk_capital * lim["max_position_pct"] / 100
                    if new_value > cap + 1e-6:
                        raise ValueError(f"position limit: {symbol} would be {new_value:,.2f}, above "
                                         f"{lim['max_position_pct']:g}% of {risk_capital:,.2f} = {cap:,.2f}")
                    if held == 0 and len(v["positions"]) >= lim["max_open_positions"]:
                        raise ValueError(f"open-position limit ({lim['max_open_positions']}) reached")
                    avg = ((held * pos[0]["avg_price"]) + notional + fee) / (held + qty) if pos and held else \
                        (notional + fee) / qty
                    self.db.execute("INSERT OR REPLACE INTO paper_positions(account_id, symbol, qty, avg_price, "
                                    "updated) VALUES (?,?,?,?,?)", (a["id"], symbol, held + qty, avg, time.time()))
                    self.db.execute("UPDATE paper_accounts SET cash=cash-? WHERE id=?", (notional + fee, a["id"]))
                else:
                    if qty > held + 1e-12:
                        raise ValueError(f"can't sell {qty:g} {symbol}: only {held:g} held (no short selling)")
                    qty = min(qty, held)
                    notional = qty * fill
                    fee = notional * fee_r
                    realized = (fill - pos[0]["avg_price"]) * qty - fee
                    left = held - qty
                    if left <= 1e-12:
                        self.db.execute("DELETE FROM paper_positions WHERE account_id=? AND symbol=?",
                                        (a["id"], symbol))
                    else:
                        self.db.execute("UPDATE paper_positions SET qty=?, updated=? WHERE account_id=? AND symbol=?",
                                        (left, time.time(), a["id"], symbol))
                    self.db.execute("UPDATE paper_accounts SET cash=cash+? WHERE id=?", (notional - fee, a["id"]))
                oid = self._order(a, symbol, side, qty, fill, fee, realized, "filled", reason, source,
                                  tick["source"])
                self.log("order", f"{side.upper()} {qty:.8g} {symbol} @ {fill:,.6g} (fee {fee:,.4f})"
                         + (f", realised {realized:+,.2f}" if realized is not None else "")
                         + (f" - {reason}" if reason else ""), a["id"], symbol,
                         {"order": oid, "price": tick["price"], "fill": fill}, source)
                self._audit(source, "trading.paper_order", oid, f"{side} {qty:.8g} {symbol} @ {fill:.6g}")
                self.check_losses(a["id"], live=False)
                return self.order(oid)
            except (ValueError, TradingHalted, DataError) as e:
                oid = self._order(a, symbol, side, float(qty or 0), None, 0.0, None, "rejected", str(e), source, "")
                self.log("rejected", f"{side.upper()} {symbol} rejected: {e}" + (f" (reason given: {reason})"
                                                                                 if reason else ""),
                         a["id"], symbol, {"order": oid}, source)
                return self.order(oid)

    def _fresh_price(self, symbol: str, lim: dict) -> dict:
        tick = self.price_fn(symbol)
        age = time.time() - float(tick.get("time", 0))
        if age > lim["max_price_age_s"]:
            raise DataError(f"market data unreliable: the price is {age:.0f} s old (limit {lim['max_price_age_s']} s)")
        lc = self._last_close(symbol)
        if lc and time.time() - lc["ts"] < 3 * INTERVALS.get(lc["interval"], 86400) + 86400:
            dev = abs(tick["price"] / lc["close"] - 1) * 100
            if dev > lim["max_price_deviation_pct"]:
                raise DataError(f"market data unreliable: live price {tick['price']:,.6g} is {dev:.0f}% away from the "
                                f"last bar close {lc['close']:,.6g}")
        return tick

    def _order(self, a, symbol, side, qty, price, fee, realized, status, reason, source, psrc) -> str:
        oid = uuid.uuid4().hex[:10]
        self.db.execute("INSERT INTO paper_orders(id, account_id, ts, symbol, side, qty, price, fee, realized, status, "
                        "reason, source, price_source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (oid, a["id"], time.time(), symbol, side, qty, price, fee, realized, status, reason, source,
                         psrc))
        return oid

    def order(self, oid: str) -> dict:
        return self.db.query("SELECT * FROM paper_orders WHERE id=?", (oid,))[0]

    def orders(self, account: str, limit: int = 200) -> list[dict]:
        return self.db.query("SELECT * FROM paper_orders WHERE account_id=? ORDER BY ts DESC LIMIT ?",
                             (self.account(account)["id"], limit))

    # -- bots ------------------------------------------------------------------------------------------
    def add_bot(self, account: str, symbol: str, strategy: str, params: dict | None = None, interval: str = "1h",
                allocation: float = 0.2, source: str = "user") -> str:
        from jarvis.trading.strategies import resolve

        a = self.account(account)
        spec, p = resolve(strategy, params)
        if spec.name == "buy_and_hold":
            raise ValueError("buy-and-hold is a benchmark, not a bot")
        if interval not in INTERVALS:
            raise ValueError(f"interval must be one of {', '.join(INTERVALS)}")
        if not 0 < allocation <= a["limits"]["max_position_pct"] / 100:
            raise ValueError(f"allocation must be above 0 and at most the position limit "
                             f"({a['limits']['max_position_pct']:g}%)")
        bid = uuid.uuid4().hex[:8]
        enabled = 0 if source != "user" else 1          # an agent's bot waits for the user to start it
        self.db.execute("INSERT INTO bots(id, account_id, symbol, interval, strategy, params, allocation, enabled, "
                        "status, created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (bid, a["id"], norm_symbol(symbol), interval, spec.name, json.dumps(p), float(allocation),
                         enabled, "running" if enabled else "proposed: start it to run", time.time()))
        from jarvis.trading.backtest import fmt_params

        self.log("bot", f"Bot {bid} {'started' if enabled else 'proposed'}: {spec.title} {fmt_params(p)} on {norm_symbol(symbol)} "
                        f"{interval}, {allocation:.0%} per position", a["id"], norm_symbol(symbol), source=source)
        self._audit(source, "trading.add_bot", bid, f"{spec.name} {symbol} {interval}")
        return bid

    def bots(self, account: str | None = None) -> list[dict]:
        if account:
            rows = self.db.query("SELECT * FROM bots WHERE account_id=? ORDER BY created", (self.account(account)["id"],))
        else:
            rows = self.db.query("SELECT * FROM bots ORDER BY created")
        return [dict(r, params=json.loads(r["params"])) for r in rows]

    def set_bot(self, bid: str, enabled: bool, source: str) -> None:
        if enabled and source != "user":
            raise PermissionError("only the user can start a bot")
        if enabled and self.halted():
            raise TradingHalted("trading is halted; resume it first")
        self.db.execute("UPDATE bots SET enabled=?, status=? WHERE id=?",
                        (int(enabled), "running" if enabled else f"stopped by {source}", bid))
        self.log("bot", f"Bot {bid} {'started' if enabled else 'stopped'}", source=source)

    def delete_bot(self, bid: str, source: str) -> None:
        self.db.execute("DELETE FROM bots WHERE id=?", (bid,))
        self.log("bot", f"Bot {bid} deleted", source=source)

    def run_bot(self, b: dict, refresh: bool = True) -> str:
        """One evaluation: top up bars, check data quality, act only on a newly closed bar. Returns what happened."""
        from jarvis.trading.strategies import signals

        a = self.account(b["account_id"])
        sym, iv = b["symbol"], b["interval"]
        if refresh:
            self.market.fetch_binance(sym, iv, days=max(30, INTERVALS[iv] * 400 // 86400 + 1))
        bars = self.market.bars(sym, iv, limit=600)
        q = quality(bars[-120:], iv)
        if not q["ok"]:
            why = "market data unreliable: " + "; ".join(q["issues"])
            self.db.execute("UPDATE bots SET enabled=0, status=? WHERE id=?", (f"paused: {why}", b["id"]))
            self.log("decision", f"Bot {b['id']} paused, {why}", a["id"], sym, source=f"bot:{b['id']}")
            self._notify("Paper bot paused", f"{sym}: {why}")
            return "paused (data)"
        last = bars[-1]["ts"]
        if b["last_bar"] and last <= b["last_bar"]:
            return "no new bar"
        target = signals(b["strategy"], bars, b["params"])[-1]
        pos = self.db.query("SELECT qty FROM paper_positions WHERE account_id=? AND symbol=?", (a["id"], sym))
        held = pos[0]["qty"] if pos else 0.0
        self.db.execute("UPDATE bots SET last_bar=? WHERE id=?", (last, b["id"]))
        why = f"{b['strategy']} signal {'long' if target else 'flat'} at the {fmt_ts(last)} bar close {bars[-1]['close']:,.6g}"
        if target == 1 and held == 0:
            v = self.valuation(a["id"], live=False)
            value = b["allocation"] * min(v["equity"], a["start_cash"])
            o = self.place(a["id"], sym, "buy", value=value, source=f"bot:{b['id']}", reason=why)
            return f"buy {o['status']}" + (f": {o['reason']}" if o["status"] == "rejected" else "")
        if target == 0 and held > 0:
            o = self.place(a["id"], sym, "sell", qty=held, source=f"bot:{b['id']}", reason=why)
            return f"sell {o['status']}" + (f": {o['reason']}" if o["status"] == "rejected" else "")
        self.log("decision", f"Bot {b['id']}: no trade ({why}; {'holding' if held else 'no position'})", a["id"],
                 sym, source=f"bot:{b['id']}")
        return "hold"

    # -- alerts ------------------------------------------------------------------------------------------
    def add_alert(self, symbol: str, op: str, price: float, note: str = "", source: str = "user") -> str:
        if op not in ("above", "below"):
            raise ValueError("op must be above or below")
        if not float(price) > 0:
            raise ValueError("price must be positive")
        aid = uuid.uuid4().hex[:8]
        self.db.execute("INSERT INTO alerts(id, symbol, op, price, note, created) VALUES (?,?,?,?,?,?)",
                        (aid, norm_symbol(symbol), op, float(price), note, time.time()))
        self.log("alert", f"Alert {aid}: {norm_symbol(symbol)} {op} {float(price):,.6g}", symbol=norm_symbol(symbol),
                 source=source)
        return aid

    def alerts(self, active_only: bool = False) -> list[dict]:
        return self.db.query("SELECT * FROM alerts" + (" WHERE active=1" if active_only else "") +
                             " ORDER BY created DESC")

    def cancel_alert(self, aid: str) -> None:
        self.db.execute("UPDATE alerts SET active=0 WHERE id=?", (aid,))

    def check_alerts(self) -> list[str]:
        fired = []
        for al in self.alerts(active_only=True):
            try:
                p = self.price_fn(al["symbol"])["price"]
            except Exception:  # noqa: BLE001
                continue
            if (al["op"] == "above" and p >= al["price"]) or (al["op"] == "below" and p <= al["price"]):
                self.db.execute("UPDATE alerts SET active=0, triggered=? WHERE id=?", (time.time(), al["id"]))
                text = f"{al['symbol']} is {p:,.6g} ({al['op']} {al['price']:,.6g})" + (f": {al['note']}" if al["note"]
                                                                                      else "")
                self.log("alert", "Alert triggered: " + text, symbol=al["symbol"])
                self._notify("Price alert", text)
                fired.append(text)
        return fired

    # -- the scheduled tick -------------------------------------------------------------------------------
    def tick(self) -> dict:
        """Run due bots, check loss limits and alerts. Cheap when there is nothing to do (no network)."""
        out = {"bots": {}, "alerts": [], "breaches": {}}
        if not self.halted():
            for b in [b for b in self.bots() if b["enabled"]]:
                try:
                    out["bots"][b["id"]] = self.run_bot(b)
                except Exception as e:  # noqa: BLE001  (network, data): pause rather than trade blind
                    self.db.execute("UPDATE bots SET status=? WHERE id=?", (f"error: {str(e)[:160]}", b["id"]))
                    self.log("decision", f"Bot {b['id']} skipped this run: {e}", b["account_id"], b["symbol"],
                             source=f"bot:{b['id']}")
                    out["bots"][b["id"]] = f"error: {e}"
        for a in self.accounts():
            if self.positions(a["id"]):
                try:
                    v = self.check_losses(a["id"], live=True)
                    if v["breaches"]:
                        out["breaches"][a["name"]] = v["breaches"]
                except Exception:  # noqa: BLE001
                    pass
        if self.alerts(active_only=True):
            out["alerts"] = self.check_alerts()
        return out

    # -- stage E: performance report -----------------------------------------------------------------------
    def performance(self, account: str, live: bool = True) -> dict:
        from jarvis.trading import indicators as ind

        v = self.valuation(account, live)
        a = v["account"]
        eq = self.db.query("SELECT ts, equity FROM equity WHERE account_id=? ORDER BY ts", (a["id"],))
        curve = [e["equity"] for e in eq] + [v["equity"]]
        dd = ind.max_drawdown(curve)[0] if curve else 0.0
        fills = self.db.query("SELECT * FROM paper_orders WHERE account_id=? AND status='filled' ORDER BY ts",
                              (a["id"],))
        sells = [o for o in fills if o["side"] == "sell" and o["realized"] is not None]
        days = (time.time() - a["created"]) / 86400
        rejected = self.db.query("SELECT COUNT(*) AS n FROM paper_orders WHERE account_id=? AND status='rejected'",
                                 (a["id"],))[0]["n"]
        return {"account": a["name"], "currency": a["currency"], "start_cash": a["start_cash"], "equity": v["equity"],
                "cash": v["cash"], "return": v["return"], "max_drawdown": dd, "days": days, "fills": len(fills),
                "closed_trades": len(sells), "wins": sum(1 for o in sells if o["realized"] > 0),
                "realized": sum(o["realized"] for o in sells), "fees": sum(o["fee"] for o in fills),
                "rejected": rejected, "positions": v["positions"], "halted": a["halted"], "halt_reason": a["halt_reason"],
                "global_halt": self.halted(), "notes": v["notes"],
                "enough": days >= 30 and len(sells) >= 20}

    def performance_text(self, account: str | None = None, live: bool = True) -> str:
        p = self.performance(account, live)
        c = p["currency"]
        lines = [f"{SIM_NOTE} Account {p['account']}: equity {p['equity']:,.2f} {c} from {p['start_cash']:,.2f} "
                 f"({p['return']:+.2%}), cash {p['cash']:,.2f}, max drawdown {p['max_drawdown']:.1%}, running "
                 f"{p['days']:.1f} days.",
                 f"- {p['fills']} fill(s), {p['closed_trades']} closed trade(s)"
                 + (f", {p['wins']} winning" if p["closed_trades"] else "") + f", realised {p['realized']:+,.2f}, "
                 f"fees {p['fees']:,.2f}, {p['rejected']} order(s) rejected by the risk checks"]
        for pos in p["positions"]:
            lines.append(f"- Holding {pos['qty']:.8g} {pos['symbol']} at {pos['price']:,.6g} ({pos['price_source']}), "
                         f"value {pos['value']:,.2f}, unrealised {pos['unrealized']:+,.2f}")
        if p["global_halt"]:
            lines.append(f"- TRADING HALTED: {p['global_halt']}")
        if p["halted"]:
            lines.append(f"- Account halted: {p['halt_reason']}")
        lines += [f"- Note: {n}" for n in p["notes"]]
        if not p["enough"]:
            lines.append("- Too early to judge: a meaningful evaluation needs at least 30 days and 20 closed trades. "
                         "Short paper results are mostly noise.")
        return "\n".join(lines)
