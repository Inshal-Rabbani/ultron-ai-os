"""The trading lab service: one per app, lazily created, with its own database file (trading.db)."""
from __future__ import annotations

import logging
from pathlib import Path

from jarvis.trading import backtest as bt
from jarvis.trading import indicators as ind
from jarvis.trading.data import DataError, MarketData, TradingDB, fmt_ts, norm_symbol, quality, quote_of
from jarvis.trading.paper import PaperBroker

log = logging.getLogger(__name__)
ERRORS = (ValueError, DataError, PermissionError, RuntimeError)


class TradingLab:
    def __init__(self, services, db_path: str | Path | None = None, http_get=None, price_fn=None):
        self.services = services
        if db_path is None:
            main = str(getattr(services.store, "path", ":memory:"))
            db_path = ":memory:" if main == ":memory:" else Path(main).with_name("trading.db")
        self.db = TradingDB(db_path)
        self.market = MarketData(self.db, http_get)
        self.broker = PaperBroker(self.db, self.market, price_fn, audit=self._audit, notify=self._notify)
        try:
            from jarvis.core import events

            services.bus.subscribe(events.EMERGENCY_STOP, self._on_stop)
        except Exception:  # noqa: BLE001
            log.exception("could not subscribe to emergency stop")

    def _audit(self, actor, action, target="", detail=""):
        try:
            self.services.audit.record(actor if actor in ("user", "agent", "risk") else "trading", action, target,
                                       "write", "done", detail)
        except Exception:  # noqa: BLE001
            log.exception("audit failed")

    def _notify(self, title, text):
        try:
            self.services.notify(title, text)
        except Exception:  # noqa: BLE001
            pass

    def _on_stop(self, ev) -> None:
        data = getattr(ev, "data", {}) or {}
        if data.get("active", True) and not self.broker.halted():
            self.broker.halt_all("JARVIS emergency stop", source="user")

    # -- market data and analysis ---------------------------------------------------------------------
    def ensure(self, symbol: str, interval: str = "1d", days: int = 730, refresh: bool = True) -> list[dict]:
        symbol = norm_symbol(symbol)
        have = self.market.bars(symbol, interval, limit=1)
        src = self.db.query("SELECT source FROM symbols WHERE symbol=?", (symbol,))
        if refresh and (not src or src[0]["source"] == "binance"):
            self.market.fetch_binance(symbol, interval, days)
        elif not have:
            raise DataError(f"no data for {symbol} {interval}: import a CSV for it or use a Binance pair like BTCUSDT")
        last = self.market.bars(symbol, interval, limit=1)
        if not last:
            raise DataError(f"no data for {symbol} {interval}")
        # only the requested window, measured back from the newest bar (CSV data can end in the past)
        return self.market.bars(symbol, interval, start=last[0]["ts"] - int(days) * 86400)

    def is_crypto(self, symbol: str) -> bool:
        src = self.db.query("SELECT source FROM symbols WHERE symbol=?", (norm_symbol(symbol),))
        return bool(src and src[0]["source"] == "binance") or bool(quote_of(norm_symbol(symbol)))

    def analysis_text(self, symbol: str, interval: str = "1d", refresh: bool = True) -> str:
        bars = self.ensure(symbol, interval, 400, refresh)
        s = ind.snapshot(bars)
        q = quality(bars, interval, daily_market=not self.is_crypto(symbol))
        sym = norm_symbol(symbol)

        def f(k):
            v = s.get(k)
            return "n/a" if v is None else f"{v:,.6g}"
        trend = []
        if s.get("sma50") and s.get("sma200"):
            trend.append("50-bar average above the 200-bar average" if s["sma50"] > s["sma200"]
                         else "50-bar average below the 200-bar average")
        if s.get("rsi14") is not None:
            trend.append(f"RSI {s['rsi14']:.0f}" + (" (overbought zone)" if s["rsi14"] > 70 else " (oversold zone)"
                                                    if s["rsi14"] < 30 else ""))
        return (f"{sym} {interval}, last close {f('close')} at {fmt_ts(bars[-1]['ts'])} ({s['change_1']:+.2%} on the bar), "
                f"{len(bars)} bars from {fmt_ts(bars[0]['ts'])}.\n"
                f"- SMA20 {f('sma20')}, SMA50 {f('sma50')}, SMA200 {f('sma200')}, EMA20 {f('ema20')}\n"
                f"- RSI14 {f('rsi14')}, MACD {f('macd')} vs signal {f('macd_signal')}, ATR14 {f('atr14')}\n"
                f"- Bollinger {f('bb_lower')} to {f('bb_upper')}; range of the last 252 bars {f('low_52')} to {f('high_52')}\n"
                + (f"- Reading: {'; '.join(trend)}. Indicators describe the past; they don't predict prices.\n" if trend
                   else "")
                + ("- Data quality: OK" if q["ok"] and not q["issues"] else "- Data quality: " + "; ".join(q["issues"])))

    def backtest(self, symbol: str, strategy: str, params: dict | None = None, interval: str = "1d", days: int = 730,
                 cash: float = 10000.0, fee_bps: float = 10, slippage_bps: float = 5, allocation: float = 1.0,
                 refresh: bool = True) -> dict:
        bars = self.ensure(symbol, interval, days, refresh)
        bars = [b for b in bars if b["ts"] >= bars[-1]["ts"] - days * 86400]
        q = quality(bars, interval, daily_market=not self.is_crypto(symbol))
        res = bt.run(bars, strategy, params, cash, fee_bps, slippage_bps, allocation, interval, self.is_crypto(symbol))
        if q["issues"]:
            res["warnings"].insert(0, "Data quality: " + "; ".join(q["issues"]))
        res["symbol"] = norm_symbol(symbol)
        res["text"] = bt.summary_text(res, res["symbol"], quote_of(res["symbol"]))
        self.broker.log("backtest", res["text"].splitlines()[0] + f" -> {bt.pct(res['metrics']['total_return'])}",
                        symbol=res["symbol"], data={"params": res["params"], "metrics": {
                            k: v for k, v in res["metrics"].items() if not isinstance(v, list)}})
        return res

    def robustness(self, symbol: str, strategy: str, interval: str = "1d", days: int = 1095, refresh: bool = True,
                   **kw) -> dict:
        bars = self.ensure(symbol, interval, days, refresh)
        bars = [b for b in bars if b["ts"] >= bars[-1]["ts"] - days * 86400]
        r = bt.robustness(bars, strategy, interval=interval, crypto=self.is_crypto(symbol), **kw)
        r["text"] = bt.robustness_text(r)
        self.broker.log("backtest", f"Overfitting check {strategy} on {norm_symbol(symbol)}: "
                        + "; ".join(r["verdicts"]), symbol=norm_symbol(symbol))
        return r

    def compare(self, symbol: str, strategies: list[str] | None = None, interval: str = "1d", days: int = 730,
                refresh: bool = True, **kw) -> list[dict]:
        bars = self.ensure(symbol, interval, days, refresh)
        bars = [b for b in bars if b["ts"] >= bars[-1]["ts"] - days * 86400]
        names = strategies or ["buy_and_hold", "sma_cross", "ema_cross", "rsi_reversion", "breakout", "macd_trend",
                               "bollinger_reversion"]
        return bt.compare(bars, [(n, None) for n in names], interval=interval, crypto=self.is_crypto(symbol), **kw)

    @staticmethod
    def compare_text(rows: list[dict], symbol: str) -> str:
        ok = sorted([r for r in rows if "error" not in r], key=lambda r: -(r["sharpe"] if r["sharpe"] is not None
                                                                         else -99))
        lines = [f"Strategy comparison on {norm_symbol(symbol)} (same bars and costs, default parameters, ranked by "
                 "Sharpe):"]
        for r in ok:
            lines.append(f"- {r['title']}: return {bt.pct(r['total_return'])}, Sharpe {bt._f(r['sharpe'])}, max "
                         f"drawdown {r['max_drawdown']:.1%}, {r['trades']} trades")
        lines += [f"- {r['title']}: {r['error']}" for r in rows if "error" in r]
        lines.append("Default parameters, one period: a ranking like this is a starting point for out-of-sample "
                     "checks, not evidence of an edge. " + bt.DISCLAIMER)
        return "\n".join(lines)

    def close(self) -> None:
        self.db.close()


def get_lab(services) -> TradingLab:
    lab = services.extras.get("trading_lab")
    if lab is None:
        lab = services.extras["trading_lab"] = TradingLab(services)
    return lab
