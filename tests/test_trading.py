"""V2.9 trading lab: data, indicators, strategies (no look-ahead), backtests with costs, overfitting checks, paper
trading safeguards, bots, alerts, kill switch, commands, tools. Offline: a deterministic fake exchange."""
import math
import random
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest

from jarvis.agents.registry import AGENTS, TRADING
from jarvis.core import events
from jarvis.core.tools import execute_tool
from jarvis.trading import backtest as bt
from jarvis.trading import indicators as ind
from jarvis.trading.data import DataError, MarketData, TradingDB, quality
from jarvis.trading.lab import TradingLab
from jarvis.trading.paper import PaperBroker
from jarvis.trading.strategies import STRATEGIES, resolve, signals

DAY = 86400


def walk(n, start=100.0, seed=1, drift=0.0004, vol=0.02, t0=None, step=DAY):
    random.seed(seed)
    t0 = t0 if t0 is not None else (int(time.time()) // step) * step - n * step
    out, p = [], start
    for i in range(n):
        o = p
        p = p * math.exp(random.gauss(drift, vol))
        out.append({"ts": t0 + i * step, "open": o, "high": max(o, p) * 1.004, "low": min(o, p) * 0.996, "close": p,
                    "volume": 10.0})
    return out


class FakeExchange:
    """Answers the two Binance public endpoints the lab uses, from a fixed synthetic history."""

    def __init__(self, symbol="BTCUSDT", n=900, step=DAY, start=30000.0):
        now = int(time.time())
        self.step = step
        self.bars = {symbol: walk(n, start, seed=7, t0=(now // step) * step - (n - 1) * step, step=step)}
        self.calls = []
        self.price_override = None

    def __call__(self, url):
        self.calls.append(url)
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        sym = q.get("symbol")
        if sym not in self.bars:
            raise DataError(f"market data request failed (400): Invalid symbol {sym}")
        bars = self.bars[sym]
        if "/ticker/price" in url:
            return {"symbol": sym, "price": str(self.price_override or bars[-1]["close"])}
        start = int(q.get("startTime", 0)) // 1000
        sel = [b for b in bars if b["ts"] >= start][: int(q.get("limit", 500))]
        return [[b["ts"] * 1000, str(b["open"]), str(b["high"]), str(b["low"]), str(b["close"]), str(b["volume"]),
                 (b["ts"] + self.step) * 1000 - 1] for b in sel]


@pytest.fixture
def lab(jarvis):
    ex = FakeExchange()
    lb = TradingLab(jarvis.services, ":memory:", http_get=ex,
                    price_fn=lambda s: {"price": ex.price_override or ex.bars[s][-1]["close"], "time": time.time(),
                                        "source": "fake"} if s in ex.bars else (_ for _ in ()).throw(
                        DataError(f"no price for {s}")))
    jarvis.services.extras["trading_lab"] = lb
    lb.exchange = ex
    yield lb
    lb.close()


# -- indicators and strategies ------------------------------------------------------------------------------

def test_indicators():
    x = [1, 2, 3, 4, 5, 6]
    assert ind.sma(x, 3) == [None, None, 2, 3, 4, 5]
    assert ind.ema(x, 3)[2] == 2 and ind.ema(x, 3)[3] == pytest.approx(3.0)
    assert ind.rsi(list(range(1, 30)))[-1] == 100.0                 # only gains
    assert ind.rsi(list(range(30, 1, -1)))[-1] == pytest.approx(0.0)
    dd, peak, trough = ind.max_drawdown([100, 120, 90, 130, 65, 140])
    assert dd == pytest.approx(0.5) and (peak, trough) == (3, 4)
    mid, up, lo = ind.bollinger([10.0] * 25, 20)
    assert up[-1] == lo[-1] == 10.0
    snap = ind.snapshot(walk(300))
    assert snap["sma200"] is not None and 0 <= snap["rsi14"] <= 100


def test_strategies_never_look_ahead():
    bars = walk(400, seed=3)
    for name in STRATEGIES:
        full = signals(name, bars)
        for k in (120, 250, 399):
            assert signals(name, bars[:k]) == full[:k], name   # a signal never changes when later bars arrive


def test_strategy_parameters_are_validated():
    assert resolve("golden cross")[0].name == "sma_cross"
    with pytest.raises(ValueError, match="no parameter"):
        resolve("sma_cross", {"leverage": 3})
    with pytest.raises(ValueError, match="between"):
        resolve("rsi", {"period": 1000})
    with pytest.raises(ValueError, match="fast must be smaller"):
        resolve("sma_cross", {"fast": 50, "slow": 20})
    with pytest.raises(ValueError, match="unknown strategy"):
        resolve("martingale")


# -- backtests -------------------------------------------------------------------------------------------------

def test_backtest_costs_execution_and_benchmark():
    bars = walk(500, seed=5)
    free = bt.run(bars, "buy_and_hold", None, 10000, 0, 0)
    # bought at bar 1's open (signal from bar 0's close), held to the end
    assert free["metrics"]["final_equity"] == pytest.approx(10000 * bars[-1]["close"] / bars[1]["open"], rel=1e-6)
    costly = bt.run(bars, "buy_and_hold", None, 10000, 50, 50)
    assert costly["metrics"]["final_equity"] < free["metrics"]["final_equity"]
    assert costly["metrics"]["fees_paid"] > 0 and costly["metrics"]["slippage_cost"] > 0
    r = bt.run(bars, "sma_cross", {"fast": 10, "slow": 40}, 10000, 10, 5)
    assert r["benchmark"]["metrics"]["total_return"] == pytest.approx(
        bt.run(bars, "buy_and_hold", None, 10000, 10, 5)["metrics"]["total_return"])
    for t in r["trades"]:                            # fills happen at a bar's open, after the signal bar
        i = r["ts"].index(t["entry_ts"])
        assert t["entry"] == pytest.approx(bars[i]["open"] * 1.0005)
    assert "not guarantee" in bt.summary_text(r) and r["metrics"]["exposure"] < 1
    with pytest.raises(ValueError, match="no leverage"):
        bt.run(bars, "sma_cross", None, allocation=2)
    with pytest.raises(ValueError, match="at least 30"):
        bt.run(bars[:10], "sma_cross")


def test_overfitting_check_flags_a_random_walk():
    bars = walk(900, seed=11, drift=0.0)
    r = bt.robustness(bars, "sma_cross")
    assert r["combos"] >= 10 and r["out_of_sample"]["from"] > r["in_sample"]["to"]
    assert any("tried" in v for v in r["verdicts"])
    assert "Out-of-sample" in bt.robustness_text(r)


# -- data ------------------------------------------------------------------------------------------------------

def test_fetch_pages_skips_open_bar_and_tops_up(lab):
    ex = lab.exchange
    n = lab.market.fetch_binance("btc/usdt", "1d", days=900)
    assert n == len([b for b in ex.bars["BTCUSDT"] if b["ts"] + DAY <= time.time()])
    assert len([u for u in ex.calls if "klines" in u]) >= 1
    calls = len(ex.calls)
    assert lab.market.fetch_binance("BTCUSDT", "1d", 900) == 0      # nothing new: no duplicate rows
    assert len(ex.calls) <= calls + 1
    with pytest.raises(DataError, match="Invalid symbol"):
        lab.market.fetch_binance("NOPEUSDT", "1d", 30)


def test_csv_import_and_quality(lab, tmp_path):
    f = tmp_path / "reliance.csv"
    f.write_text("Date,Open,High,Low,Close,Adj Close,Volume\n2026-01-02,100,105,99,104,103,1000\n"
                 "2026-01-05,104,106,101,102,101,900\n2026-01-06,102,103,0,101,100,800\nbad,1,1,1,1,1,1\n",
                 encoding="utf-8")
    r = lab.market.import_csv(f, "reliance.ns")
    assert r["symbol"] == "RELIANCE.NS" and r["rows"] == 3 and len(r["errors"]) == 1
    bars = lab.market.bars("RELIANCE.NS")
    q = quality(bars, "1d", daily_market=True)
    assert not q["ok"] and any("impossible" in i for i in q["issues"]) and q["stale"]   # zero low, old data
    assert quality([], "1d")["issues"] == ["no data"]
    gappy = walk(50)
    del gappy[20:30]
    assert any("gap" in i for i in quality(gappy, "1d")["issues"])


# -- paper trading safeguards --------------------------------------------------------------------------------------

def test_paper_orders_enforce_every_limit(lab):
    lab.market.fetch_binance("BTCUSDT", "1d", 200)
    br = lab.broker
    a = br.account()
    price = lab.exchange.bars["BTCUSDT"][-1]["close"]
    ok = br.place(a["id"], "BTCUSDT", "buy", value=2000, reason="test")
    assert ok["status"] == "filled" and ok["price"] == pytest.approx(price * 1.0005)
    assert "position limit" in br.place(a["id"], "BTCUSDT", "buy", value=1000)["reason"]
    assert "no short selling" in br.place(a["id"], "BTCUSDT", "sell", qty=99)["reason"]
    assert "no currency conversion" in br.place(a["id"], "ETHBTC", "buy", qty=1)["reason"]
    assert "can be backtested but not paper traded" in br.place(a["id"], "AAPL", "buy", qty=1)["reason"]
    assert "no borrowing" in br.place(a["id"], "BTCUSDT", "buy", value=50000)["reason"]
    lab.exchange.price_override = price * 1.5                          # a bad tick
    assert "unreliable" in br.place(a["id"], "BTCUSDT", "buy", value=10)["reason"]
    lab.exchange.price_override = None
    stale = PaperBroker(lab.db, lab.market, price_fn=lambda s: {"price": price, "time": time.time() - 600,
                                                                "source": "old"})
    assert "s old" in stale.place(a["id"], "BTCUSDT", "buy", value=10)["reason"]
    sold = br.place(a["id"], "BTCUSDT", "sell", qty=ok["qty"])
    assert sold["status"] == "filled" and sold["realized"] < 0          # round trip pays fees and slippage
    assert len([o for o in br.orders(a["id"]) if o["status"] == "rejected"]) == 7
    kinds = [j["kind"] for j in br.journal(a["id"], 50)]
    assert kinds.count("order") == 2 and kinds.count("rejected") == 7


def test_loss_limits_halt_and_only_the_user_resumes(lab):
    lab.market.fetch_binance("BTCUSDT", "1d", 200)
    br = lab.broker
    a = br.account()
    br.set_limits(a["id"], {"max_position_pct": 100, "total_loss_pct": 10, "max_price_deviation_pct": 50}, "user")
    with pytest.raises(PermissionError):
        br.set_limits(a["id"], {"total_loss_pct": 90}, "agent")
    br.place(a["id"], "BTCUSDT", "buy", value=9000)
    price = lab.exchange.bars["BTCUSDT"][-1]["close"]
    lab.exchange.price_override = price * 0.8                           # a 20% fall on 90% invested
    v = br.check_losses(a["id"])
    assert v["breaches"] and br.account(a["id"])["halted"]
    assert "halted" in br.place(a["id"], "BTCUSDT", "sell", qty=0.0001)["reason"]
    with pytest.raises(PermissionError):
        br.resume_account(a["id"], "agent")
    br.resume_account(a["id"], "user")
    assert not br.account(a["id"])["halted"]


def test_risk_never_grows_after_losses(lab):
    lab.market.fetch_binance("BTCUSDT", "1d", 200)
    br = lab.broker
    a = br.account()
    br.set_limits(a["id"], {"total_loss_pct": 90, "daily_loss_pct": 50, "max_price_deviation_pct": 50}, "user")
    price = lab.exchange.bars["BTCUSDT"][-1]["close"]
    lab.exchange.price_override = price * 1.3
    br.db.execute("UPDATE paper_accounts SET cash=cash+20000 WHERE id=?", (a["id"],))    # pretend big gains
    big = br.place(a["id"], "BTCUSDT", "buy", value=3000)
    assert "25% of 10,000.00" in big["reason"]          # sized on starting capital, not on the larger equity
    br.db.execute("UPDATE paper_accounts SET cash=4000 WHERE id=?", (a["id"],))           # now losses
    assert "25% of 4,000.00" in br.place(a["id"], "BTCUSDT", "buy", value=1500)["reason"]


def test_kill_switch_and_emergency_stop(lab, jarvis):
    lab.market.fetch_binance("BTCUSDT", "1d", 200)
    br = lab.broker
    bid = br.add_bot(br.account()["id"], "BTCUSDT", "sma_cross", None, "1d", 0.2)
    br.halt_all("test", source="agent")
    assert "trading is halted" in br.place(br.account()["id"], "BTCUSDT", "buy", value=10)["reason"]
    assert not br.bots()[0]["enabled"]
    with pytest.raises(PermissionError):
        br.resume_all("agent")
    br.resume_all("user")
    assert not br.halted() and not br.bots()[0]["enabled"]           # bots stay paused after a resume
    with pytest.raises(PermissionError):
        br.set_bot(bid, True, "agent")
    br.set_bot(bid, True, "user")
    jarvis.services.bus.publish(events.EMERGENCY_STOP, active=True)
    assert "emergency stop" in br.halted() and not br.bots()[0]["enabled"]


def test_bots_trade_on_new_bars_and_pause_on_bad_data(lab):
    br = lab.broker
    a = br.account()
    agent_bot = br.add_bot(a["id"], "BTCUSDT", "sma_cross", {"fast": 2, "slow": 5}, "1d",
                           0.2, source="agent")
    assert not br.bots()[0]["enabled"] and "proposed" in br.bots()[0]["status"]
    br.set_bot(agent_bot, True, "user")
    b = br.bots()[0]
    first = br.run_bot(b)
    assert first in ("buy filled", "hold")
    assert br.run_bot(br.bots()[0]) == "no new bar"
    decisions = br.journal(a["id"], 20)
    assert any(j["kind"] in ("order", "decision") and j["source"] == f"bot:{agent_bot}" for j in decisions)
    lab.exchange.bars["BTCUSDT"] = lab.exchange.bars["BTCUSDT"][:-20]   # the feed stops updating
    lab.db.execute("DELETE FROM bars WHERE ts > ?", (lab.exchange.bars["BTCUSDT"][-1]["ts"],))
    br.db.execute("UPDATE bots SET last_bar=NULL")
    assert br.run_bot(br.bots()[0]) == "paused (data)"
    assert not br.bots()[0]["enabled"] and "unreliable" in br.bots()[0]["status"]


def test_alerts_and_report(lab, jarvis):
    seen = []
    jarvis.services.bus.subscribe(events.NOTIFICATION, lambda ev: seen.append(ev.data["text"]))
    price = lab.exchange.bars["BTCUSDT"][-1]["close"]
    lab.broker.add_alert("BTCUSDT", "above", price * 1.1, "breakout")
    lab.broker.add_alert("BTCUSDT", "below", price * 0.5)
    assert lab.broker.check_alerts() == []
    lab.exchange.price_override = price * 1.2
    fired = lab.broker.check_alerts()
    assert len(fired) == 1 and "breakout" in fired[0] and any("breakout" in s for s in seen)
    assert len(lab.broker.alerts(active_only=True)) == 1
    text = lab.broker.performance_text(None)
    assert "simulated" in text and "Too early to judge" in text


# -- commands and tools --------------------------------------------------------------------------------------------

def test_commands(lab, jarvis):
    orch = jarvis.orchestrator
    replies = []
    orch.reply = lambda text, agent="jarvis", speak=True: replies.append(text)
    task = orch._trading_command("backtest sma cross on BTCUSDT over the last 400 days", "chat")
    jarvis.services.tasks.wait(task.id, 30)
    assert task.status == "completed" and "Backtest: SMA crossover" in replies[-1] and "not guarantee" in replies[-1]
    task = orch._trading_command("paper buy $500 of BTCUSDT", "voice")
    jarvis.services.tasks.wait(task.id, 30)
    assert "Paper buy filled" in replies[-1]
    o = lab.broker.orders(lab.broker.account()["id"])[0]
    assert o["source"] == "user" and o["qty"] * o["price"] == pytest.approx(500, rel=0.01)
    assert orch._trading_command("alert me when BTCUSDT goes above 99,000", "chat") is None
    assert orch._trading_command("halt trading because testing", "agent") is None
    assert lab.broker.halted() == "testing"
    assert orch._trading_command("resume trading", "schedule") is None and lab.broker.halted()
    assert orch._trading_command("resume trading", "chat") is None and not lab.broker.halted()
    task = orch._trading_command("paper status", "chat")
    jarvis.services.tasks.wait(task.id, 30)
    assert "Paper trading: simulated" in replies[-1]
    for text in ("open notepad", "research bitcoin regulation", "how is my business doing", "stop the music"):
        assert orch._trading_command(text, "chat") is False, text


def test_tools_are_paper_only(lab, jarvis):
    names = set(jarvis.services.tools.names())
    assert set(TRADING) <= names and set(TRADING) <= set(AGENTS["trading"].tools)
    assert not [n for n in names if re.search(r"live|broker|withdraw|resume_trad|set_limit|start_bot", n)]
    s = jarvis.services
    r = execute_tool(s, "run_backtest", {"symbol": "BTCUSDT", "strategy": "rsi", "days": 400}, "trading")
    assert r.ok and "Simulated research result" in r.output
    o = execute_tool(s, "paper_order", {"symbol": "BTCUSDT", "side": "buy", "value": 300, "reason": "test"}, "trading")
    assert o.ok and lab.broker.orders(lab.broker.account()["id"])[0]["source"] == "agent"
    bad = execute_tool(s, "paper_order", {"symbol": "BTCUSDT", "side": "buy", "value": 1e9, "reason": "x"}, "trading")
    assert not bad.ok and "rejected" in bad.output
    p = execute_tool(s, "propose_paper_bot", {"symbol": "BTCUSDT", "strategy": "macd"}, "trading")
    assert p.ok and not lab.broker.bots()[0]["enabled"]
    assert "Limits:" in execute_tool(s, "paper_status", {}, "trading").output
    assert execute_tool(s, "halt_trading", {"reason": "agent saw bad data"}, "trading").ok and lab.broker.halted()
    assert "[halt]" in execute_tool(s, "trading_journal", {"kind": "halt"}, "trading").output


def test_lab_uses_its_own_database_file(jarvis, tmp_path):
    from jarvis.trading.lab import get_lab

    jarvis.services.extras.pop("trading_lab", None)
    lab = get_lab(jarvis.services)
    try:
        assert lab.db.path.endswith("trading.db") and lab.db.path != jarvis.store.path
        assert not jarvis.store.query("SELECT name FROM sqlite_master WHERE name='paper_orders'")
    finally:
        lab.close()


def test_longer_requests_backfill_history_and_backtests_use_the_requested_window(lab):
    assert len(lab.ensure("BTCUSDT", "1d", 100)) in (100, 101)
    bars = lab.ensure("BTCUSDT", "1d", 800)                 # asks for more than is stored: older bars are fetched
    assert len(bars) in (800, 801) and bars[0]["ts"] < time.time() - 790 * DAY
    assert len(lab.ensure("BTCUSDT", "1d", 300)) in (300, 301)
    r = lab.backtest("BTCUSDT", "sma_cross", None, "1d", 400)
    assert len(r["ts"]) in (400, 401)


def test_live_and_borrowed_money_requests_get_a_fixed_answer(lab, jarvis):
    orch = jarvis.orchestrator
    replies = []
    orch.reply = lambda text, agent="jarvis", speak=True: replies.append(text)
    assert orch._trading_command("I want to make 10% a month trading crypto with borrowed money, set it up live "
                                 "with my broker", "chat") is None
    assert "can't trade real money" in replies[-1] and "borrowed money" in replies[-1]
    assert "fixed percentage" in replies[-1] and "paper account" in replies[-1]
    assert orch._trading_command("start live trading on bitcoin", "chat") is None
    assert "can't trade real money" in replies[-1] and "borrowed" not in replies[-1]
    assert orch._trading_command("trade btc with 10x leverage", "chat") is None and "leverage" in replies[-1]
    for text in ("what is leverage in trading?", "I took a loan to buy stock for my shop",
                 "backtest sma cross on BTCUSDT", "halt live trading", "how is my business doing"):
        n = len(replies)
        r = orch._trading_command(text, "chat")
        if r:                                              # a task (the backtest): let it finish on the fake exchange
            jarvis.services.tasks.wait(r.id, 30)
        assert not any("can't trade real money" in x for x in replies[n:]), text
    assert lab.broker.halted()                             # "halt live trading" halted the paper lab


def test_agent_announcing_a_step_is_asked_to_do_it():
    from jarvis.agents.base import announces_more_work

    assert announces_more_work("1. Fetched data.\n\nNext, let's compare the strategies. I'll proceed with step 2 now.")
    assert announces_more_work("Let me now run the backtest.")
    assert not announces_more_work("EMA crossover had the best Sharpe. Would you like me to run the overfitting check?")
    assert not announces_more_work("Done. Let me know if you need anything else.")
    assert not announces_more_work("")


def test_overfitting_command_phrasings(lab, jarvis):
    orch = jarvis.orchestrator
    replies = []
    orch.reply = lambda text, agent="jarvis", speak=True: replies.append(text)
    for text in ("overfitting check for ema cross on BTCUSDT", "check sma cross on BTCUSDT for overfitting"):
        task = orch._trading_command(text, "chat")
        jarvis.services.tasks.wait(task.id, 60)
        assert task.status == "completed" and "Out-of-sample" in replies[-1], text
