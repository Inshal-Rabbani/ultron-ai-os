"""Technical indicators (pure Python, no look-ahead: value i uses bars 0..i only). None until enough data."""
from __future__ import annotations

import math


def sma(x: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(x)
    s = 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(x: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(x)
    if len(x) < n:
        return out
    k = 2 / (n + 1)
    e = sum(x[:n]) / n
    out[n - 1] = e
    for i in range(n, len(x)):
        e = x[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(x: list[float], n: int = 14) -> list[float | None]:
    """Wilder's RSI."""
    out: list[float | None] = [None] * len(x)
    if len(x) <= n:
        return out
    gains = [max(x[i] - x[i - 1], 0) for i in range(1, len(x))]
    losses = [max(x[i - 1] - x[i], 0) for i in range(1, len(x))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(x)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def macd(x: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    ef, es = ema(x, fast), ema(x, slow)
    line = [a - b if a is not None and b is not None else None for a, b in zip(ef, es)]
    start = next((i for i, v in enumerate(line) if v is not None), len(x))
    sig_part = ema([v for v in line[start:]], signal) if start < len(x) else []
    sig = [None] * start + sig_part
    hist = [a - b if a is not None and b is not None else None for a, b in zip(line, sig)]
    return line, sig, hist


def bollinger(x: list[float], n: int = 20, k: float = 2.0):
    mid = sma(x, n)
    up: list[float | None] = [None] * len(x)
    lo: list[float | None] = [None] * len(x)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        m = mid[i]
        sd = math.sqrt(sum((v - m) ** 2 for v in w) / n)
        up[i], lo[i] = m + k * sd, m - k * sd
    return mid, up, lo


def atr(high: list[float], low: list[float], close: list[float], n: int = 14) -> list[float | None]:
    tr = [high[0] - low[0]] + [max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
                               for i in range(1, len(close))]
    out: list[float | None] = [None] * len(close)
    if len(tr) < n:
        return out
    a = sum(tr[:n]) / n
    out[n - 1] = a
    for i in range(n, len(tr)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def highest(x: list[float], n: int) -> list[float | None]:
    return [max(x[i - n + 1:i + 1]) if i >= n - 1 else None for i in range(len(x))]


def lowest(x: list[float], n: int) -> list[float | None]:
    return [min(x[i - n + 1:i + 1]) if i >= n - 1 else None for i in range(len(x))]


def returns(x: list[float]) -> list[float]:
    return [x[i] / x[i - 1] - 1 for i in range(1, len(x)) if x[i - 1]]


def volatility(x: list[float], periods_per_year: float) -> float | None:
    r = returns(x)
    if len(r) < 2:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((v - m) ** 2 for v in r) / (len(r) - 1)) * math.sqrt(periods_per_year)


def max_drawdown(equity: list[float]) -> tuple[float, int, int]:
    """(drawdown as a positive fraction, peak index, trough index)."""
    peak, peak_i, best = (equity[0] if equity else 0), 0, (0.0, 0, 0)
    for i, v in enumerate(equity):
        if v > peak:
            peak, peak_i = v, i
        if peak > 0 and (peak - v) / peak > best[0]:
            best = ((peak - v) / peak, peak_i, i)
    return best


def snapshot(bars: list[dict]) -> dict:
    """The latest values of the common indicators, for analysis answers."""
    c = [b["close"] for b in bars]
    h = [b["high"] for b in bars]
    lo = [b["low"] for b in bars]
    if len(c) < 2:
        return {}
    m_line, m_sig, _ = macd(c)
    mid, up, low_b = bollinger(c)
    out = {"close": c[-1], "change_1": c[-1] / c[-2] - 1, "sma20": sma(c, 20)[-1], "sma50": sma(c, 50)[-1],
           "sma200": sma(c, 200)[-1], "ema20": ema(c, 20)[-1], "rsi14": rsi(c)[-1], "macd": m_line[-1],
           "macd_signal": m_sig[-1], "bb_upper": up[-1], "bb_lower": low_b[-1], "atr14": atr(h, lo, c)[-1],
           "high_52": max(h[-252:]), "low_52": min(lo[-252:]), "bars": len(c)}
    return out
