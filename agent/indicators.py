"""Higher-timeframe levels, trend bias, volatility rank and expected move.

Pure functions over daily bars so they are easy to test.
"""
from __future__ import annotations

import math
from statistics import mean, pstdev


def closes(bars: list[dict]) -> list[float]:
    return [float(b["close"]) for b in bars]


def sma(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    return mean(values[-n:])


def weekly_bars(bars: list[dict]) -> list[dict]:
    """Group daily bars into ISO weeks."""
    import datetime as dt

    weeks: dict[tuple, dict] = {}
    for b in bars:
        d = dt.date.fromisoformat(b["date"])
        key = d.isocalendar()[:2]
        w = weeks.get(key)
        if w is None:
            weeks[key] = {"date": b["date"], "open": float(b["open"]), "high": float(b["high"]),
                          "low": float(b["low"]), "close": float(b["close"])}
        else:
            w["high"] = max(w["high"], float(b["high"]))
            w["low"] = min(w["low"], float(b["low"]))
            w["close"] = float(b["close"])
    return [weeks[k] for k in sorted(weeks)]


def pivots(bars: list[dict], side: int = 2) -> tuple[list[float], list[float]]:
    """Swing highs and lows: a bar higher (lower) than `side` bars on each side."""
    highs, lows = [], []
    for i in range(side, len(bars) - side):
        h = float(bars[i]["high"])
        lo = float(bars[i]["low"])
        window = bars[i - side:i + side + 1]
        if h == max(float(x["high"]) for x in window):
            highs.append(h)
        if lo == min(float(x["low"]) for x in window):
            lows.append(lo)
    return highs, lows


def htf_levels(bars: list[dict], price: float) -> tuple[float | None, float | None]:
    """Nearest weekly support below price and resistance above it.

    Falls back to daily swings when the weekly chart has none on that side.
    """
    w = weekly_bars(bars[-260:])
    wh, wl = pivots(w, side=2)
    dh, dl = pivots(bars[-120:], side=3)
    below = [x for x in wl if x < price] or [x for x in dl if x < price]
    above = [x for x in wh if x > price] or [x for x in dh if x > price]
    support = max(below) if below else None
    resistance = min(above) if above else None
    return support, resistance


def trend_bias(bars: list[dict]) -> str:
    """bullish, bearish or neutral from price vs the 50-day and the 20-day slope."""
    c = closes(bars)
    if len(c) < 60:
        return "neutral"
    s50 = sma(c, 50)
    s20_now = sma(c, 20)
    s20_then = mean(c[-25:-5])
    price = c[-1]
    if price > s50 and s20_now > s20_then:
        return "bullish"
    if price < s50 and s20_now < s20_then:
        return "bearish"
    return "neutral"


def realized_vol(c: list[float], n: int = 20) -> float | None:
    if len(c) < n + 1:
        return None
    rets = [math.log(c[i] / c[i - 1]) for i in range(len(c) - n, len(c))]
    return pstdev(rets) * math.sqrt(252)


def hv_rank(bars: list[dict], n: int = 20, lookback: int = 252) -> float | None:
    """Rank of today's realized vol within the past year, 0 to 100.

    Used as a stand-in for IV rank until enough daily IV snapshots are stored.
    """
    c = closes(bars)
    if len(c) < n + 60:
        return None
    series = []
    start = max(n + 1, len(c) - lookback)
    for end in range(start, len(c) + 1):
        v = realized_vol(c[:end], n)
        if v is not None:
            series.append(v)
    if len(series) < 30:
        return None
    lo, hi, now = min(series), max(series), series[-1]
    return 0.0 if hi == lo else round(100 * (now - lo) / (hi - lo), 1)


def iv_rank(history: list[float], current: float) -> float | None:
    """IV rank from stored daily ATM IV snapshots (needs at least 30)."""
    if len(history) < 30 or current is None:
        return None
    lo, hi = min(history + [current]), max(history + [current])
    return 0.0 if hi == lo else round(100 * (current - lo) / (hi - lo), 1)


def expected_move(price: float, iv: float, dte: int) -> float:
    """One standard deviation move in dollars by expiration."""
    return price * iv * math.sqrt(max(dte, 1) / 365)


def avg_volume(bars: list[dict], n: int = 20) -> float:
    vols = [float(b.get("volume") or 0) for b in bars[-n:]]
    return mean(vols) if vols else 0.0
