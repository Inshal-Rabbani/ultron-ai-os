"""Market data: the lab's own database, authorised sources and data-quality checks.

Sources:
* Binance public market data (data-api.binance.vision, the documented market-data-only endpoint; no key, no
  account). Crypto pairs such as BTCUSDT.
* CSV files the user exported themselves (broker, exchange or data-vendor downloads), for stocks, indices or anything.
Sites that require logins or that put bot checks in front of downloads are not scraped.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

INTERVALS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
BINANCE = "https://data-api.binance.vision/api/v3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL, interval TEXT NOT NULL, ts INTEGER NOT NULL,     -- bar open time, unix seconds (UTC)
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL, fetched REAL NOT NULL, PRIMARY KEY (symbol, interval, ts)
);
CREATE TABLE IF NOT EXISTS symbols (
    symbol TEXT PRIMARY KEY, quote TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
);
"""


class DataError(ValueError):
    pass


class TradingDB:
    """A small SQLite wrapper for the lab's own database file (separate from jarvis.db)."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")

    def script(self, sql: str) -> None:
        with self._lock:
            self.conn.executescript(sql)

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def many(self, sql: str, rows: list[tuple]) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def close(self) -> None:
        with self._lock:
            self.conn.close()


def norm_symbol(s: str) -> str:
    return re.sub(r"[^A-Z0-9.\-^=]", "", str(s).upper().replace("/", ""))


def quote_of(symbol: str) -> str:
    for q in ("USDT", "USDC", "FDUSD", "BUSD", "BTC", "ETH", "BNB", "EUR", "TRY", "BRL", "INR"):
        if symbol.endswith(q) and len(symbol) > len(q):
            return q
    return ""


class MarketData:
    def __init__(self, db: TradingDB, http_get=None):
        self.db = db
        self.db.script(SCHEMA)
        self._get = http_get                     # injectable for tests (url -> parsed JSON)

    # -- storage ------------------------------------------------------------------------------------
    def store(self, symbol: str, interval: str, bars: list[dict], source: str) -> int:
        now = time.time()
        rows = [(symbol, interval, int(b["ts"]), float(b["open"]), float(b["high"]), float(b["low"]),
                 float(b["close"]), float(b.get("volume") or 0), source, now) for b in bars]
        self.db.many("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        self.db.execute("INSERT OR REPLACE INTO symbols(symbol, quote, source) VALUES (?,?,?)",
                        (symbol, quote_of(symbol), source))
        return len(rows)

    def bars(self, symbol: str, interval: str = "1d", start: int | None = None, end: int | None = None,
             limit: int | None = None) -> list[dict]:
        sql, args = "SELECT * FROM bars WHERE symbol=? AND interval=?", [norm_symbol(symbol), interval]
        if start is not None:
            sql += " AND ts>=?"
            args.append(int(start))
        if end is not None:
            sql += " AND ts<=?"
            args.append(int(end))
        if limit:
            rows = self.db.query(sql + " ORDER BY ts DESC LIMIT ?", (*args, int(limit)))
            return list(reversed(rows))
        return self.db.query(sql + " ORDER BY ts", tuple(args))

    def symbols(self) -> list[dict]:
        return self.db.query("SELECT s.symbol, s.quote, s.source, b.interval, COUNT(*) AS n, MIN(b.ts) AS first, "
                             "MAX(b.ts) AS last FROM symbols s JOIN bars b ON b.symbol=s.symbol GROUP BY s.symbol, "
                             "b.interval ORDER BY s.symbol")

    # -- Binance public market data ------------------------------------------------------------------
    def _json(self, url: str):
        if self._get is not None:
            return self._get(url)
        from jarvis.browser.web import safe_get

        r = safe_get(url, timeout=20)
        if r.status_code == 429 or r.status_code == 418:
            raise DataError("the exchange is rate-limiting requests; try again in a minute")
        if r.status_code >= 400:
            try:
                msg = r.json().get("msg", "")
            except Exception:  # noqa: BLE001
                msg = r.text[:200]
            raise DataError(f"market data request failed ({r.status_code}): {msg}")
        return r.json()

    def fetch_binance(self, symbol: str, interval: str = "1d", days: int = 365) -> int:
        """Download (or top up) candles. Only closed bars are stored: the bar still forming is skipped."""
        symbol = norm_symbol(symbol)
        if interval not in INTERVALS:
            raise DataError(f"interval must be one of {', '.join(INTERVALS)}")
        step = INTERVALS[interval]
        now = int(time.time())
        have = self.db.query("SELECT MIN(ts) AS first, MAX(ts) AS last FROM bars WHERE symbol=? AND interval=?",
                             (symbol, interval))[0]
        want = now - int(days) * 86400 - step                  # one bar of margin: "now" is mid-bar
        total = 0
        if have["first"] and have["first"] > want + step:        # asked for more history than is stored: backfill
            total += self._pull(symbol, interval, step, want, have["first"], now)
        start = max(want, (have["last"] + step) if have["last"] else 0)
        total += self._pull(symbol, interval, step, start, now - step, now)
        if total == 0 and not have["last"]:
            raise DataError(f"no data for {symbol} (is it a Binance spot pair, e.g. BTCUSDT?)")
        return total

    def _pull(self, symbol: str, interval: str, step: int, start: int, stop: int, now: int) -> int:
        """Page through klines from start until stop (exclusive), storing closed bars."""
        total = 0
        while start < stop:
            url = (f"{BINANCE}/klines?symbol={symbol}&interval={interval}&startTime={start * 1000}&limit=1000")
            raw = self._json(url)
            if not isinstance(raw, list):
                raise DataError(f"unexpected reply for {symbol}: {str(raw)[:200]}")
            bars = [{"ts": int(k[0]) // 1000, "open": k[1], "high": k[2], "low": k[3], "close": k[4],
                     "volume": k[5]} for k in raw if int(k[6]) // 1000 < now and int(k[0]) // 1000 < stop]
            if bars:
                total += self.store(symbol, interval, bars, "binance")
            if not bars or len(raw) < 1000:
                break
            start = bars[-1]["ts"] + step
        return total

    def latest_price(self, symbol: str) -> dict:
        """Current price from the public ticker, with its time. Raises DataError if it can't be trusted."""
        symbol = norm_symbol(symbol)
        d = self._json(f"{BINANCE}/ticker/price?symbol={symbol}")
        try:
            price = float(d["price"])
        except (KeyError, TypeError, ValueError) as e:
            raise DataError(f"no price for {symbol}") from e
        if not price > 0:
            raise DataError(f"invalid price for {symbol}: {price}")
        return {"symbol": symbol, "price": price, "time": time.time(), "source": "binance ticker"}

    # -- CSV import -----------------------------------------------------------------------------------
    def import_csv(self, path: str | Path, symbol: str, interval: str = "1d") -> dict:
        """OHLC(V) CSV exported by the user. Uses 'Adj Close' only if there is no 'Close'."""
        symbol = norm_symbol(symbol)
        if not symbol:
            raise DataError("give the symbol this file is for")
        text = Path(path).read_bytes().decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(io.StringIO(text), dialect))
        if len(rows) < 2:
            raise DataError("the file has no data rows")
        head = [h.strip().lower() for h in rows[0]]

        def col(*names):
            for n in names:
                if n in head:
                    return head.index(n)
            return None
        ci = {"ts": col("date", "datetime", "time", "timestamp", "open time"), "open": col("open"),
              "high": col("high"), "low": col("low"), "close": col("close", "close price", "last", "adj close"),
              "volume": col("volume", "vol", "shares traded")}
        missing = [k for k in ("ts", "open", "high", "low", "close") if ci[k] is None]
        if missing:
            raise DataError(f"missing columns {missing} in {rows[0]}")
        bars, errors = [], []
        for n, r in enumerate(rows[1:], start=2):
            try:
                ts = parse_ts(r[ci["ts"]])
                vals = {k: float(r[i].replace(",", "")) for k, i in ci.items() if k not in ("ts", "volume")}
                vol = float(r[ci["volume"]].replace(",", "") or 0) if ci["volume"] is not None and r[ci["volume"]] \
                    else 0.0
                bars.append({"ts": ts, **vals, "volume": vol})
            except (ValueError, IndexError) as e:
                errors.append(f"line {n}: {e}")
        if not bars:
            raise DataError("no valid rows: " + "; ".join(errors[:3]))
        added = self.store(symbol, interval, bars, f"csv:{Path(path).name}")
        return {"symbol": symbol, "rows": added, "errors": errors[:20], "first": min(b["ts"] for b in bars),
                "last": max(b["ts"] for b in bars)}


def parse_ts(s: str) -> int:
    s = str(s).strip()
    if re.fullmatch(r"\d{12,13}", s):
        return int(s) // 1000
    if re.fullmatch(r"\d{9,10}", s):
        return int(s)
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%d-%b-%Y", "%d %b %Y",
                "%b %d, %Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return int(dt.datetime.strptime(s[:19].replace("Z", ""), fmt).replace(tzinfo=dt.timezone.utc).timestamp())
        except ValueError:
            continue
    raise ValueError(f"unreadable date {s!r}")


# -- data quality --------------------------------------------------------------------------------------

def quality(bars: list[dict], interval: str, now: float | None = None, daily_market: bool = False) -> dict:
    """Problems that make results or paper fills untrustworthy: bad prices, gaps, duplicates, stale data, jumps.
    daily_market=True tolerates weekend/holiday gaps (stock exchanges)."""
    step = INTERVALS.get(interval, 86400)
    issues: list[str] = []
    if not bars:
        return {"ok": False, "issues": ["no data"], "stale": True, "bars": 0}
    bad = [b for b in bars if min(b["open"], b["high"], b["low"], b["close"]) <= 0 or b["high"] < b["low"]
           or not (b["low"] <= b["close"] <= b["high"]) or not (b["low"] <= b["open"] <= b["high"])]
    if bad:
        issues.append(f"{len(bad)} bar(s) with impossible prices (e.g. {fmt_ts(bad[0]['ts'])})")
    tol = step * (4 if daily_market and step >= 86400 else 1.5)
    gaps = [(a["ts"], b["ts"]) for a, b in zip(bars, bars[1:]) if b["ts"] - a["ts"] > tol]
    if gaps:
        issues.append(f"{len(gaps)} gap(s) in the data (largest after {fmt_ts(max(gaps, key=lambda g: g[1] - g[0])[0])})")
    jumps = [b for a, b in zip(bars, bars[1:]) if a["close"] > 0 and abs(b["close"] / a["close"] - 1) > 0.5]
    if jumps:
        issues.append(f"{len(jumps)} move(s) over 50% in one bar (check for splits or bad ticks)")
    age = (now or time.time()) - (bars[-1]["ts"] + step)
    stale = age > step * (4 if daily_market and step >= 86400 else 2) + 300
    return {"ok": not bad and not stale, "issues": issues + ([f"the last bar is {age / 3600:.1f} h old"] if stale
                                                             else []),
            "stale": stale, "bars": len(bars), "gaps": len(gaps)}


def fmt_ts(ts: int | float) -> str:
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M").replace(" 00:00", "")
