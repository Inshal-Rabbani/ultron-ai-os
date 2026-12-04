"""Strategies are fixed, named rules with parameters, never code written by an agent. Each turns bars into a target
exposure per bar: 1 = fully invested (long), 0 = cash. Long-only and unlevered by design (no shorting, no margin:
never trade with borrowed money). The signal for bar i uses data up to bar i's close; the backtester executes it at
the next bar's open, so there is no look-ahead."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from jarvis.trading import indicators as ind


@dataclass
class StrategySpec:
    name: str
    title: str
    params: dict[str, tuple[float, float, float]]      # name -> (default, min, max)
    describe: str
    fn: Callable = field(repr=False)


def _sma_cross(bars, fast=20, slow=50):
    c = [b["close"] for b in bars]
    f, s = ind.sma(c, int(fast)), ind.sma(c, int(slow))
    return [1 if a is not None and b is not None and a > b else 0 for a, b in zip(f, s)]


def _ema_cross(bars, fast=12, slow=26):
    c = [b["close"] for b in bars]
    f, s = ind.ema(c, int(fast)), ind.ema(c, int(slow))
    return [1 if a is not None and b is not None and a > b else 0 for a, b in zip(f, s)]


def _rsi_reversion(bars, period=14, buy_below=30, sell_above=55):
    r = ind.rsi([b["close"] for b in bars], int(period))
    out, pos = [], 0
    for v in r:
        if v is not None:
            if pos == 0 and v < buy_below:
                pos = 1
            elif pos == 1 and v > sell_above:
                pos = 0
        out.append(pos)
    return out


def _breakout(bars, entry=20, exit=10):
    """Donchian breakout: buy above the previous `entry`-bar high, sell below the previous `exit`-bar low."""
    h, lo, c = [b["high"] for b in bars], [b["low"] for b in bars], [b["close"] for b in bars]
    hi_n, lo_n = ind.highest(h, int(entry)), ind.lowest(lo, int(exit))
    out, pos = [], 0
    for i in range(len(c)):
        if i > 0 and hi_n[i - 1] is not None and lo_n[i - 1] is not None:
            if pos == 0 and c[i] > hi_n[i - 1]:
                pos = 1
            elif pos == 1 and c[i] < lo_n[i - 1]:
                pos = 0
        out.append(pos)
    return out


def _macd_trend(bars, fast=12, slow=26, signal=9):
    line, sig, _ = ind.macd([b["close"] for b in bars], int(fast), int(slow), int(signal))
    return [1 if a is not None and b is not None and a > b else 0 for a, b in zip(line, sig)]


def _bollinger_reversion(bars, period=20, width=2.0):
    c = [b["close"] for b in bars]
    mid, up, lo = ind.bollinger(c, int(period), float(width))
    out, pos = [], 0
    for i, v in enumerate(c):
        if lo[i] is not None:
            if pos == 0 and v < lo[i]:
                pos = 1
            elif pos == 1 and v > mid[i]:
                pos = 0
        out.append(pos)
    return out


def _buy_and_hold(bars):
    return [1] * len(bars)


STRATEGIES: dict[str, StrategySpec] = {s.name: s for s in [
    StrategySpec("buy_and_hold", "Buy and hold", {}, "Invest everything on the first bar and hold (the benchmark).",
                 _buy_and_hold),
    StrategySpec("sma_cross", "SMA crossover", {"fast": (20, 2, 200), "slow": (50, 5, 400)},
                 "Invested while the fast simple moving average is above the slow one.", _sma_cross),
    StrategySpec("ema_cross", "EMA crossover", {"fast": (12, 2, 200), "slow": (26, 5, 400)},
                 "Invested while the fast exponential moving average is above the slow one.", _ema_cross),
    StrategySpec("rsi_reversion", "RSI mean reversion",
                 {"period": (14, 2, 50), "buy_below": (30, 5, 50), "sell_above": (55, 40, 95)},
                 "Buy when RSI drops below buy_below, sell when it rises above sell_above.", _rsi_reversion),
    StrategySpec("breakout", "Donchian breakout", {"entry": (20, 5, 200), "exit": (10, 2, 100)},
                 "Buy above the previous entry-bar high, sell below the previous exit-bar low.", _breakout),
    StrategySpec("macd_trend", "MACD trend", {"fast": (12, 2, 50), "slow": (26, 5, 100), "signal": (9, 2, 30)},
                 "Invested while the MACD line is above its signal line.", _macd_trend),
    StrategySpec("bollinger_reversion", "Bollinger mean reversion", {"period": (20, 5, 100), "width": (2.0, 1.0, 4.0)},
                 "Buy below the lower band, sell when the price is back above the middle band.", _bollinger_reversion),
]}


def resolve(name: str, params: dict | None = None) -> tuple[StrategySpec, dict]:
    key = str(name or "").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {"sma": "sma_cross", "ma_cross": "sma_cross", "moving_average_crossover": "sma_cross",
               "golden_cross": "sma_cross", "ema": "ema_cross", "rsi": "rsi_reversion", "donchian": "breakout",
               "macd": "macd_trend", "bollinger": "bollinger_reversion", "bb": "bollinger_reversion",
               "hold": "buy_and_hold", "benchmark": "buy_and_hold"}
    spec = STRATEGIES.get(aliases.get(key, key))
    if spec is None:
        raise ValueError(f"unknown strategy {name!r} (available: {', '.join(STRATEGIES)})")
    p = {k: v[0] for k, v in spec.params.items()}
    for k, v in (params or {}).items():
        if k not in spec.params:
            raise ValueError(f"{spec.name} has no parameter {k!r} (parameters: {', '.join(spec.params) or 'none'})")
        lo, hi = spec.params[k][1], spec.params[k][2]
        v = float(v)
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
        p[k] = v
    if "fast" in p and "slow" in p and p["fast"] >= p["slow"]:
        raise ValueError("fast must be smaller than slow")
    return spec, p


def signals(name: str, bars: list[dict], params: dict | None = None) -> list[int]:
    spec, p = resolve(name, params)
    return spec.fn(bars, **p)
