"""Agent tools for the trading lab (V2.9). Research and simulation only.

There is no tool for live orders, broker connections or credentials. Agents can analyse, backtest, place PAPER
orders (every risk check applies), propose bots (they start only when the user starts them), set alerts and halt
trading. Resuming trading, changing risk limits and starting bots are the user's decisions.
"""
from __future__ import annotations

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk

SYM = {"type": "string", "description": "e.g. BTCUSDT (Binance spot pair) or a symbol imported from CSV"}
IV = {"type": "string", "enum": ["1m", "5m", "15m", "1h", "4h", "1d", "1w"]}
NOTE = "[Simulated research result. Never present it as a promise or prediction of profit.]\n"


def _lab(ctx: ToolContext):
    from jarvis.trading.lab import get_lab

    return get_lab(ctx.services)


def _fail(e: Exception) -> ToolResult:
    return ToolResult(False, f"Can't do that: {e}", recoverable=True)


def register(reg: ToolRegistry) -> None:
    from jarvis.trading.lab import ERRORS

    @tool(reg, "market_analysis",
          "Latest price data and technical indicators (moving averages, RSI, MACD, Bollinger, ATR, 52-bar range) "
          "with a data-quality check. Downloads public market data for Binance pairs.",
          {"symbol": SYM, "interval": IV}, ["symbol"])
    def market_analysis(ctx: ToolContext, symbol: str, interval: str = "1d") -> ToolResult:
        try:
            return ToolResult(True, _lab(ctx).analysis_text(symbol, interval or "1d"))
        except ERRORS as e:
            return _fail(e)

    @tool(reg, "run_backtest",
          "Backtest a built-in strategy on historical data with fees and slippage, against buy-and-hold. "
          "Strategies: sma_cross(fast, slow), ema_cross(fast, slow), rsi_reversion(period, buy_below, sell_above), "
          "breakout(entry, exit), macd_trend(fast, slow, signal), bollinger_reversion(period, width), buy_and_hold.",
          {"symbol": SYM, "strategy": {"type": "string"}, "params": {"type": "object"}, "interval": IV,
           "days": {"type": "integer"}, "fee_bps": {"type": "number"}, "slippage_bps": {"type": "number"}},
          ["symbol", "strategy"])
    def run_backtest(ctx: ToolContext, symbol: str, strategy: str, params: dict | None = None, interval: str = "1d",
                     days: int = 730, fee_bps: float = 10, slippage_bps: float = 5) -> ToolResult:
        try:
            r = _lab(ctx).backtest(symbol, strategy, params or {}, interval or "1d", int(days or 730),
                                   fee_bps=float(fee_bps), slippage_bps=float(slippage_bps))
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, NOTE + r["text"], {"return": r["metrics"]["total_return"]})

    @tool(reg, "check_overfitting",
          "Stage C check: optimise a strategy's parameters on the first 70% of the data, test them on the unseen "
          "last 30%, and check sensitivity to parameters and to doubled costs.",
          {"symbol": SYM, "strategy": {"type": "string"}, "interval": IV, "days": {"type": "integer"}},
          ["symbol", "strategy"])
    def check_overfitting(ctx: ToolContext, symbol: str, strategy: str, interval: str = "1d",
                          days: int = 1095) -> ToolResult:
        try:
            return ToolResult(True, NOTE + _lab(ctx).robustness(symbol, strategy, interval or "1d",
                                                                int(days or 1095))["text"])
        except ERRORS as e:
            return _fail(e)

    @tool(reg, "compare_strategies", "Run every built-in strategy on the same data and costs and rank them.",
          {"symbol": SYM, "interval": IV, "days": {"type": "integer"}}, ["symbol"])
    def compare_strategies(ctx: ToolContext, symbol: str, interval: str = "1d", days: int = 730) -> ToolResult:
        lab = _lab(ctx)
        try:
            return ToolResult(True, NOTE + lab.compare_text(lab.compare(symbol, None, interval or "1d",
                                                                        int(days or 730)), symbol))
        except ERRORS as e:
            return _fail(e)

    @tool(reg, "paper_status", "The paper-trading account: equity, cash, positions, results, halts and the risk "
                               "limits in force.", {"account": {"type": "string"}})
    def paper_status(ctx: ToolContext, account: str = "") -> ToolResult:
        lab = _lab(ctx)
        try:
            a = lab.broker.account(account or None)
            lim = ", ".join(f"{k} {v:g}" for k, v in a["limits"].items())
            bots = [f"{b['id']} {b['strategy']} {b['symbol']} {b['interval']} ({b['status']})"
                    for b in lab.broker.bots(a["id"])]
            return ToolResult(True, lab.broker.performance_text(a["id"]) + f"\n- Limits: {lim}"
                              + ("\n- Bots: " + "; ".join(bots) if bots else ""))
        except ERRORS as e:
            return _fail(e)

    @tool(reg, "paper_order",
          "Place a PAPER (simulated) market order. Fills at the live public price plus slippage and fees after all "
          "risk checks (cash, position limit, loss limits, fresh data, halts). Give qty or value (in the account "
          "currency). No real money is involved and no real order is ever sent.",
          {"symbol": SYM, "side": {"type": "string", "enum": ["buy", "sell"]}, "qty": {"type": "number"},
           "value": {"type": "number"}, "reason": {"type": "string", "description": "why (kept in the journal)"},
           "account": {"type": "string"}},
          ["symbol", "side", "reason"], risk=Risk.WRITE,
          summary=lambda a: f"Paper {a.get('side')} {a.get('qty') or a.get('value')} {a.get('symbol')} (simulated)")
    def paper_order(ctx: ToolContext, symbol: str, side: str, reason: str, qty: float | None = None,
                    value: float | None = None, account: str = "") -> ToolResult:
        lab = _lab(ctx)
        try:
            o = lab.broker.place(lab.broker.account(account or None)["id"], symbol, side, qty, value, "agent", reason)
        except ERRORS as e:
            return _fail(e)
        if o["status"] != "filled":
            return ToolResult(False, f"Paper order rejected: {o['reason']}", {"id": o["id"]}, recoverable=False)
        return ToolResult(True, f"Paper order {o['id']} filled: {o['side']} {o['qty']:.8g} {o['symbol']} @ "
                                f"{o['price']:,.6g}, fee {o['fee']:,.4f} (simulated).", {"id": o["id"]}, True,
                          "order recorded")

    @tool(reg, "propose_paper_bot",
          "Propose a paper-trading bot that runs a built-in strategy on new bars. It is created STOPPED: the user "
          "starts it on the Trading page. allocation = fraction of capital per position (within the position limit).",
          {"symbol": SYM, "strategy": {"type": "string"}, "params": {"type": "object"}, "interval": IV,
           "allocation": {"type": "number"}, "account": {"type": "string"}},
          ["symbol", "strategy"], risk=Risk.WRITE, summary=lambda a: f"Propose paper bot {a.get('strategy')} "
                                                                     f"on {a.get('symbol')}")
    def propose_paper_bot(ctx: ToolContext, symbol: str, strategy: str, params: dict | None = None,
                          interval: str = "1h", allocation: float = 0.2, account: str = "") -> ToolResult:
        lab = _lab(ctx)
        try:
            bid = lab.broker.add_bot(lab.broker.account(account or None)["id"], symbol, strategy, params or {},
                                     interval or "1h", float(allocation), source="agent")
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, f"Bot {bid} proposed (stopped). The user can start it on the Trading page.",
                          {"id": bid})

    @tool(reg, "trading_journal", "Recent journal entries: orders, rejections, bot decisions, halts, alerts and "
                                  "backtests.", {"limit": {"type": "integer"}, "kind": {"type": "string"}})
    def trading_journal(ctx: ToolContext, limit: int = 30, kind: str = "") -> ToolResult:
        from jarvis.trading.data import fmt_ts

        rows = _lab(ctx).broker.journal(None, max(1, min(int(limit or 30), 200)), kind or "")
        if not rows:
            return ToolResult(True, "The journal is empty.")
        return ToolResult(True, "\n".join(f"- {fmt_ts(r['ts'])} [{r['kind']}] {r['text']}" for r in rows))

    @tool(reg, "set_price_alert", "Notify the user when a symbol's price goes above or below a level.",
          {"symbol": SYM, "direction": {"type": "string", "enum": ["above", "below"]}, "price": {"type": "number"},
           "note": {"type": "string"}}, ["symbol", "direction", "price"], risk=Risk.WRITE,
          summary=lambda a: f"Alert when {a.get('symbol')} is {a.get('direction')} {a.get('price')}")
    def set_price_alert(ctx: ToolContext, symbol: str, direction: str, price: float, note: str = "") -> ToolResult:
        try:
            aid = _lab(ctx).broker.add_alert(symbol, direction, float(price), note, source="agent")
        except ERRORS as e:
            return _fail(e)
        return ToolResult(True, f"Alert {aid} set (checked every few minutes while JARVIS runs).", {"id": aid})

    @tool(reg, "halt_trading", "Emergency trading shutdown: stops all paper orders and pauses every bot. Only the "
                               "user can resume.", {"reason": {"type": "string"}}, ["reason"], risk=Risk.WRITE,
          summary=lambda a: f"Halt all trading: {a.get('reason', '')[:100]}")
    def halt_trading(ctx: ToolContext, reason: str) -> ToolResult:
        _lab(ctx).broker.halt_all(reason or "halted by an agent", source="agent")
        return ToolResult(True, "Trading halted. Only the user can resume it.")
