"""Historical backtests with costs, and the checks spec stage C asks for (fees, slippage, overfitting, drawdowns).

Execution model: a signal computed at bar i's close is filled at bar i+1's open, buying at open x (1 + slippage) and
selling at open x (1 - slippage), with a fee on every fill's value. Long-only, never more than the cash available
(no leverage). Results are a simulation on past data: they are not a forecast and say nothing certain about the
future.
"""
from __future__ import annotations

import itertools
import math
import statistics

from jarvis.trading import indicators as ind
from jarvis.trading.data import INTERVALS, fmt_ts
from jarvis.trading.strategies import resolve

DISCLAIMER = ("Simulated on past data with the stated fees and slippage. Past results do not guarantee future "
              "returns; this is research, not financial advice.")


def periods_per_year(interval: str, crypto: bool = True) -> float:
    step = INTERVALS.get(interval, 86400)
    if crypto:
        return 365 * 86400 / step
    return {"1d": 252, "1w": 52}.get(interval, 252 * 6.5 * 3600 / step)


def run(bars: list[dict], strategy: str, params: dict | None = None, cash: float = 10000.0, fee_bps: float = 10,
        slippage_bps: float = 5, allocation: float = 1.0, interval: str = "1d", crypto: bool = True,
        benchmark: bool = True) -> dict:
    spec, p = resolve(strategy, params)
    if len(bars) < 30:
        raise ValueError(f"need at least 30 bars, have {len(bars)}")
    if not 0 < allocation <= 1:
        raise ValueError("allocation must be between 0 and 1 (no leverage)")
    if fee_bps < 0 or slippage_bps < 0:
        raise ValueError("fees and slippage can't be negative")
    sig = spec.fn(bars, **p)
    fee, slip = fee_bps / 10000, slippage_bps / 10000
    units, free = 0.0, float(cash)
    equity, trades, fees_paid, slip_cost, invested_bars = [], [], 0.0, 0.0, 0
    entry = None
    for i, b in enumerate(bars):
        target = sig[i - 1] if i > 0 else 0
        if target == 1 and units == 0:
            price = b["open"] * (1 + slip)
            spend = free * allocation
            qty = spend / (price * (1 + fee))
            if qty > 0:
                cost = qty * price
                f = cost * fee
                free -= cost + f
                units = qty
                fees_paid += f
                slip_cost += qty * b["open"] * slip
                entry = {"entry_ts": b["ts"], "entry": price, "qty": qty, "cost": cost + f}
        elif target == 0 and units > 0:
            price = b["open"] * (1 - slip)
            value = units * price
            f = value * fee
            free += value - f
            fees_paid += f
            slip_cost += units * b["open"] * slip
            pnl = value - f - entry["cost"]
            trades.append({**entry, "exit_ts": b["ts"], "exit": price, "pnl": pnl, "return": pnl / entry["cost"]})
            units, entry = 0.0, None
        if units > 0:
            invested_bars += 1
        equity.append(free + units * b["close"])
    if entry is not None:                         # still open: marked to the last close, not counted as closed
        value = units * bars[-1]["close"]
        open_trade = {**entry, "exit_ts": None, "exit": bars[-1]["close"], "pnl": value - entry["cost"],
                      "return": (value - entry["cost"]) / entry["cost"]}
    else:
        open_trade = None
    res = {"strategy": spec.name, "title": spec.title, "params": p, "fee_bps": fee_bps, "slippage_bps": slippage_bps,
           "allocation": allocation, "interval": interval, "start": bars[0]["ts"], "end": bars[-1]["ts"], "bars": len(bars),
           "equity": equity, "ts": [b["ts"] for b in bars], "trades": trades, "open_trade": open_trade,
           "metrics": metrics(equity, trades, cash, interval, crypto, invested_bars, fees_paid, slip_cost),
           "disclaimer": DISCLAIMER}
    if benchmark and spec.name != "buy_and_hold":
        bh = run(bars, "buy_and_hold", None, cash, fee_bps, slippage_bps, 1.0, interval, crypto, benchmark=False)
        res["benchmark"] = {"metrics": bh["metrics"], "equity": bh["equity"]}
    res["warnings"] = warnings(res, interval)
    return res


def metrics(equity: list[float], trades: list[dict], cash: float, interval: str, crypto: bool, invested: int,
            fees: float, slip: float) -> dict:
    ppy = periods_per_year(interval, crypto)
    r = [equity[i] / equity[i - 1] - 1 for i in range(1, len(equity)) if equity[i - 1] > 0]
    years = len(equity) / ppy
    total = equity[-1] / cash - 1
    mean = statistics.fmean(r) if r else 0.0
    sd = statistics.stdev(r) if len(r) > 1 else 0.0
    down = [x for x in r if x < 0]
    dsd = math.sqrt(sum(x * x for x in down) / len(r)) if r and down else 0.0
    dd, peak_i, trough_i = ind.max_drawdown(equity)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    cagr = (equity[-1] / cash) ** (1 / years) - 1 if years > 0 and equity[-1] > 0 else None
    return {
        "start_equity": cash, "final_equity": round(equity[-1], 2), "total_return": total,
        "cagr": cagr if years >= 0.25 else None, "volatility": sd * math.sqrt(ppy) if sd else 0.0,
        "sharpe": mean / sd * math.sqrt(ppy) if sd else None, "sortino": mean / dsd * math.sqrt(ppy) if dsd else None,
        "max_drawdown": dd, "calmar": (cagr / dd) if cagr is not None and dd > 0 and years >= 0.25 else None,
        "trades": len(trades), "win_rate": len(wins) / len(trades) if trades else None,
        "profit_factor": (sum(t["pnl"] for t in wins) / -sum(t["pnl"] for t in losses))
        if losses and sum(t["pnl"] for t in losses) < 0 else None,
        "avg_trade": statistics.fmean([t["return"] for t in trades]) if trades else None,
        "exposure": invested / len(equity) if equity else 0.0, "fees_paid": round(fees, 2),
        "slippage_cost": round(slip, 2), "years": years, "drawdown_peak": peak_i, "drawdown_trough": trough_i}


def warnings(res: dict, interval: str) -> list[str]:
    m, w = res["metrics"], []
    if m["years"] < 1:
        w.append(f"Short history ({m['years']:.1f} years): results this short are mostly noise.")
    if m["trades"] < 10 and res["strategy"] != "buy_and_hold":
        w.append(f"Only {m['trades']} closed trade(s): too few to tell skill from luck.")
    if m["max_drawdown"] > 0.3:
        w.append(f"Max drawdown {m['max_drawdown']:.0%}: expect to sit through losses this deep.")
    costs = m["fees_paid"] + m["slippage_cost"]
    gross = m["final_equity"] - m["start_equity"] + costs
    if costs > 0 and gross > 0 and costs > 0.25 * gross:
        w.append(f"Fees and slippage took {costs / gross:.0%} of the gross profit: the result depends on cheap "
                 "execution.")
    b = res.get("benchmark")
    if b and b["metrics"]["total_return"] > m["total_return"]:
        w.append(f"Buy-and-hold did better over this period ({b['metrics']['total_return']:+.1%} vs "
                 f"{m['total_return']:+.1%}).")
    return w


# -- stage C: overfitting checks ---------------------------------------------------------------------------

def grid(strategy: str, steps=(0.5, 0.75, 1.0, 1.5, 2.0), limit: int = 60) -> list[dict]:
    spec, base = resolve(strategy)
    axes = []
    for k, (default, lo, hi) in spec.params.items():
        vals = sorted({min(hi, max(lo, round(default * s, 2) if isinstance(default, float) and default % 1 else
                                        round(default * s))) for s in steps})
        axes.append([(k, v) for v in vals])
    combos = []
    for combo in itertools.product(*axes) if axes else [()]:
        p = dict(combo)
        if "fast" in p and "slow" in p and p["fast"] >= p["slow"]:
            continue
        combos.append(p)
    return combos[:limit]


def robustness(bars: list[dict], strategy: str, cash: float = 10000.0, fee_bps: float = 10,
               slippage_bps: float = 5, interval: str = "1d", crypto: bool = True, split: float = 0.7) -> dict:
    """Optimise on the first `split` of the data, then test the chosen parameters on the rest (never seen during the
    search). Also reports how sensitive the result is to the parameters and to doubled costs."""
    cut = int(len(bars) * split)
    ins, oos = bars[:cut], bars[cut:]
    if len(ins) < 60 or len(oos) < 30:
        raise ValueError(f"need more data for an out-of-sample test (have {len(bars)} bars)")
    combos = grid(strategy)

    def score(r):
        s = r["metrics"]["sharpe"]
        return s if s is not None else -99
    tried = []
    for p in combos:
        try:
            tried.append((p, run(ins, strategy, p, cash, fee_bps, slippage_bps, 1.0, interval, crypto, False)))
        except ValueError:
            continue
    if not tried:
        raise ValueError("no parameter set could be tested")
    best_p, best = max(tried, key=lambda t: score(t[1]))
    out = run(oos, strategy, best_p, cash, fee_bps, slippage_bps, 1.0, interval, crypto)
    sharpe_all = sorted(score(r) for _, r in tried)
    costly = run(bars, strategy, best_p, cash, fee_bps * 2, slippage_bps * 2, 1.0, interval, crypto, False)
    normal = run(bars, strategy, best_p, cash, fee_bps, slippage_bps, 1.0, interval, crypto, False)
    res = {"strategy": strategy, "combos": len(tried), "best_params": best_p,
           "in_sample": {"from": fmt_ts(ins[0]["ts"]), "to": fmt_ts(ins[-1]["ts"]), **_brief(best["metrics"])},
           "out_of_sample": {"from": fmt_ts(oos[0]["ts"]), "to": fmt_ts(oos[-1]["ts"]), **_brief(out["metrics"])},
           "oos_benchmark": _brief(out["benchmark"]["metrics"]) if out.get("benchmark") else None,
           "median_in_sample_sharpe": sharpe_all[len(sharpe_all) // 2],
           "double_costs_return": costly["metrics"]["total_return"], "normal_costs_return": normal["metrics"]["total_return"]}
    v = []
    i_s, o_s = res["in_sample"]["sharpe"], res["out_of_sample"]["sharpe"]
    if i_s is not None and (o_s is None or o_s < i_s * 0.5):
        v.append(f"Out-of-sample Sharpe {_f(o_s)} vs {_f(i_s)} in-sample: the edge mostly disappeared on unseen "
                 "data (likely overfitting).")
    if len(tried) >= 20:
        v.append(f"{len(tried)} parameter sets were tried; the best in-sample result is flattered by that search.")
    if i_s is not None and res["median_in_sample_sharpe"] < i_s * 0.5:
        v.append("The best parameters are much better than typical ones: the result is fragile to the parameters.")
    if res["double_costs_return"] < 0 <= res["normal_costs_return"]:
        v.append("With double fees and slippage the strategy loses money: it depends on cheap execution.")
    b = res["oos_benchmark"]
    if b and o_s is not None and b["sharpe"] is not None and b["sharpe"] >= o_s:
        v.append("Out of sample, buy-and-hold had an equal or better risk-adjusted return.")
    res["verdicts"] = v or ["No overfitting warning signs in these checks (that does not make future profits likely)."]
    return res


def _brief(m: dict) -> dict:
    return {"total_return": m["total_return"], "sharpe": m["sharpe"], "max_drawdown": m["max_drawdown"],
            "trades": m["trades"]}


def _f(v) -> str:
    return "n/a" if v is None else f"{v:.2f}"


def compare(bars: list[dict], strategies: list[tuple[str, dict | None]], **kw) -> list[dict]:
    rows = []
    for name, params in strategies:
        try:
            r = run(bars, name, params, benchmark=False, **kw)
            rows.append({"strategy": r["strategy"], "title": r["title"], "params": r["params"], **r["metrics"]})
        except ValueError as e:
            rows.append({"strategy": name, "title": name, "params": params or {}, "error": str(e)})
    return rows


def fmt_params(p: dict) -> str:
    return "(" + ", ".join(f"{k}={v:g}" for k, v in p.items()) + ")"


def pct(v) -> str:
    return "n/a" if v is None else f"{v:+.1%}"


def summary_text(res: dict, symbol: str = "", currency: str = "") -> str:
    m = res["metrics"]
    cur = f" {currency}" if currency else ""
    where = " ".join(x for x in (symbol, res.get("interval", "")) if x)
    lines = [f"Backtest: {res['title']}{(' ' + fmt_params(res['params'])) if res['params'] else ''}"
             + (f" on {where}" if where else "") + f", {fmt_ts(res['start'])} to {fmt_ts(res['end'])} ({res['bars']} bars), fees {res['fee_bps']:g} bps,"
             f" slippage {res['slippage_bps']:g} bps.",
             f"- Return {pct(m['total_return'])}" + (f" (CAGR {pct(m['cagr'])})" if m["cagr"] is not None else "")
             + f", final equity {m['final_equity']:,.2f}{cur}; max drawdown {m['max_drawdown']:.1%}; Sharpe "
             f"{_f(m['sharpe'])}; volatility {m['volatility']:.1%}/yr",
             f"- {m['trades']} closed trade(s)" + (f", win rate {m['win_rate']:.0%}" if m["win_rate"] is not None else "")
             + (f", profit factor {m['profit_factor']:.2f}" if m["profit_factor"] is not None else "")
             + f"; invested {m['exposure']:.0%} of the time; fees {m['fees_paid']:,.2f}, slippage {m['slippage_cost']:,.2f}"]
    if res.get("open_trade"):
        lines.append(f"- A position is still open (marked at the last close: {pct(res['open_trade']['return'])})")
    if res.get("benchmark"):
        b = res["benchmark"]["metrics"]
        lines.append(f"- Buy-and-hold over the same bars: {pct(b['total_return'])}, max drawdown {b['max_drawdown']:.1%}, "
                     f"Sharpe {_f(b['sharpe'])}")
    for w in res.get("warnings", []):
        lines.append(f"- Warning: {w}")
    lines.append(res["disclaimer"])
    return "\n".join(lines)


def robustness_text(r: dict) -> str:
    i, o = r["in_sample"], r["out_of_sample"]
    lines = [f"Overfitting check for {r['strategy']}: {r['combos']} parameter sets optimised on {i['from']} to "
             f"{i['to']}, best {fmt_params(r['best_params'])}.",
             f"- In-sample: return {pct(i['total_return'])}, Sharpe {_f(i['sharpe'])}, max drawdown "
             f"{i['max_drawdown']:.1%}, {i['trades']} trades",
             f"- Out-of-sample ({o['from']} to {o['to']}, unseen): return {pct(o['total_return'])}, Sharpe "
             f"{_f(o['sharpe'])}, max drawdown {o['max_drawdown']:.1%}, {o['trades']} trades"]
    if r.get("oos_benchmark"):
        lines.append(f"- Buy-and-hold out-of-sample: return {pct(r['oos_benchmark']['total_return'])}, Sharpe "
                     f"{_f(r['oos_benchmark']['sharpe'])}")
    lines.append(f"- Whole period with double costs: {pct(r['double_costs_return'])} (normal costs "
                 f"{pct(r['normal_costs_return'])})")
    lines += [f"- {v}" for v in r["verdicts"]]
    lines.append(DISCLAIMER)
    return "\n".join(lines)
