"""Stocks-in-play opening range breakout (after Zarattini, Barbon and Aziz, 2024).

Each day, rank liquid stocks ($5+, $1M+ a day traded, daily range over $0.50) by first-5-minute
volume against their own 14-day average for that 5 minutes. Take the top N with relative volume
of at least 1:
  - The first 5-minute bar sets the direction: closed up -> long, closed down -> short.
  - Entry: a stop order at that bar's high (long) or low (short), live from 9:35 to the close.
    Fills at the level, or at the bar's open if it gapped through, plus slippage.
  - Stop: a fraction of the 14-day average daily range (ATR) from the entry.
  - Exit: the close (15:55 bar), or a target in R when one is set.
  - When one bar touches the entry and the stop, the stop is assumed hit.
Costs: max($0.01, 0.05% of the price) a share each way.
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.common import score  # noqa: E402


def hm(t):
    return t[11:16]


def slip(px):
    return max(0.01, 0.0005 * px)


def trade(bars, atr, p):
    """bars: one day's 5-minute bars. Returns (R, % return on the position value) or None."""
    k = p["or_bars"]
    if len(bars) < k + 2 or hm(bars[0][0]) != "09:30":
        return None
    first = bars[:k]
    o, c = first[0][1], first[-1][4]
    hi, lo = max(b[2] for b in first), min(b[3] for b in first)
    if c > o:
        side = 1
    elif c < o:
        side = -1
    else:
        return None
    if side < 0 and not p["shorts"]:
        return None
    level = hi if side > 0 else lo
    entry = stop = None
    for i in range(k, len(bars)):
        b = bars[i]
        if hm(b[0]) > p["last_entry"]:
            return None
        bo, bh, bl = b[1], b[2], b[3]
        if (side > 0 and bh >= level) or (side < 0 and bl <= level):
            raw = max(level, bo) if side > 0 else min(level, bo)
            entry = raw + side * slip(raw)
            risk = p["stop_atr"] * atr
            stop = entry - side * risk
            target = entry + side * p["target_r"] * risk if p["target_r"] else None
            start = i
            break
    if entry is None:
        return None
    exit_px = None
    for j in range(start, len(bars)):
        b = bars[j]
        bo, bh, bl, bc = b[1], b[2], b[3], b[4]
        if j == start and p.get("lenient"):
            # 5-minute bars can't show whether the stop was touched after the entry inside the same
            # bar; lenient counts it only if the bar closed past the stop.
            hit_stop = (bc <= stop) if side > 0 else (bc >= stop)
        else:
            hit_stop = (bl <= stop) if side > 0 else (bh >= stop)
        if hit_stop:
            exit_px = (min(stop, bo) if side > 0 else max(stop, bo)) if j > start else stop
            break
        if target is not None and ((side > 0 and bh >= target) or (side < 0 and bl <= target)) and j > start:
            exit_px = target
            break
        if hm(b[0]) >= "15:55":
            exit_px = bc
            break
    if exit_px is None:
        exit_px = bars[-1][4]
    exit_px -= side * slip(exit_px)
    pnl = side * (exit_px - entry)
    return pnl / (p["stop_atr"] * atr), pnl / entry


def run(bundle, p):
    trades = []
    for d in sorted(bundle["inplay_rank"]):
        rows = [r for r in bundle["inplay_rank"][d] if r[1] >= p["min_rv"]][:p["top"]]
        for sym, rv, atr in rows:
            bars = bundle["inplay"].get(f"{sym}|{d}")
            if not bars:
                continue
            res = trade(bars, atr, p)
            if res:
                trades.append({"day": d, "sym": sym, "rv": rv, "r": round(res[0], 3),
                               "pct": res[1], "usd": round(500 * res[1], 2)})
    return trades


GRID = {"top": [1, 3, 5, 10, 20], "stop_atr": [0.05, 0.10, 0.20], "target_r": [None, 2, 4],
        "shorts": [True, False], "or_bars": [1, 3], "min_rv": [1.0], "last_entry": ["15:00"]}
LIVE_IDEA = {"top": 20, "stop_atr": 0.10, "target_r": None, "shorts": True, "or_bars": 1, "min_rv": 1.0,
             "last_entry": "15:00"}


def grid(bundle):
    out = []
    keys = list(GRID)
    for combo in itertools.product(*(GRID[k] for k in keys)):
        p = dict(zip(keys, combo))
        tr = run(bundle, p)
        s = score(tr)
        if tr:
            s["avg_pct"] = round(100 * sum(t["pct"] for t in tr) / len(tr), 3)
        out.append({"params": p, **s})
    return out
