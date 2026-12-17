"""Momentum backtest on 5-minute bars: the live opening-range breakout rules and variations.

Fill assumptions (deliberately a bit harsh, these are $1 to $10 stocks):
  - Entry at the 5-minute bar close that confirms the break, plus COST (half the bid/ask and slippage).
  - Exits pay COST too. A stop fills at the stop, or at the bar's open if it gapped through.
  - When one bar touches both the stop and a take-profit, the stop is assumed to fill first.
Sizing matches the bot: 5% of a $500 account at risk, position at most 25% of the account.
"""
from __future__ import annotations

import itertools
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import ta as TA  # noqa: E402
from backtest.common import bars_dicts, score  # noqa: E402

EQUITY = 500.0
RISK_PCT = 0.05
MAX_POS_PCT = 0.25
STOP_RANGE = (0.04, 0.10)
MAX_NAMES = 10
EOD = "15:45"   # the bar starting 15:45 closes at 15:50


def hm(t: str) -> str:
    return t[11:16]


def minutes_since_open(t: str) -> int:
    h, m = int(t[11:13]), int(t[14:16])
    return (h * 60 + m) - (9 * 60 + 30)


def pick_names(day_rows: list[tuple[str, dict]], daily: dict, day: str, source: str, min_gap: float):
    """What the live bot would have watched: yesterday's closers, then gappers by early dollar volume."""
    closers, gappers = [], []
    for sym, rec in day_rows:
        bars = rec["bars"]
        h = daily.get(sym) or []
        idx = next((i for i, r in enumerate(h) if r[0] == day), None)
        if idx is None or idx < 21 or not bars:
            continue
        prev = h[idx - 1][4]
        gap = bars[0][1] / prev - 1 if prev else 0
        if rec["src"] == "closer" and source in ("all", "closers"):
            closers.append((sym, rec, idx))
        elif rec["src"] == "gap" and source in ("all", "gappers") and gap >= min_gap and 1 <= bars[0][1] <= 10:
            early = [b for b in bars if hm(b[0]) < "09:35"]
            dv = sum(b[4] * b[5] for b in early)
            if dv >= 1_000_000 / 6:     # live needs $1M traded by its first scans; 5-minute pro-rata
                gappers.append((dv, sym, rec, idx))
    gappers.sort(key=lambda g: -g[0])
    out = closers + [(s, r, i) for _, s, r, i in gappers]
    return out[:MAX_NAMES]


def find_entry(bars, daily_rows, idx, p):
    """First bar close that meets the live breakout rules. Returns (bar index, price, or_low) or None."""
    or_end = f"{9 + (30 + p['or_min']) // 60:02d}:{(30 + p['or_min']) % 60:02d}"
    early = [b for b in bars if hm(b[0]) < or_end]
    if len(early) < max(1, p["or_min"] // 5):
        return None
    hi, lo = max(b[2] for b in early), min(b[3] for b in early)
    avg_vol = sum(r[5] for r in daily_rows[idx - 20:idx]) / 20
    if avg_vol <= 0:
        return None
    pv = v = 0.0
    for i, b in enumerate(bars):
        typ = (b[2] + b[3] + b[4]) / 3
        pv += typ * b[5]
        v += b[5]
        t = hm(b[0])
        if t < or_end:
            continue
        close_t = minutes_since_open(b[0]) + 5
        if close_t > minutes_since_open("0000-00-00 " + p["last_entry"]):
            return None
        price = b[4]
        vwap = pv / v if v else price
        if price <= hi or price > hi * (1 + p["max_ext"]) or price < vwap:
            continue
        pace = v / (avg_vol * close_t / 390)
        if pace < p["pace"]:
            continue
        if p["ta"]:
            prior = daily_rows[max(0, idx - 300):idx]
            closes = [r[4] for r in prior]
            if len(closes) < 21 or (len(closes) >= 6 and price / closes[-6] > 2.0):
                return None
            today_bar = [daily_rows[idx][0], bars[0][1], max(x[2] for x in bars[:i + 1]),
                         min(x[3] for x in bars[:i + 1]), price, v]
            tech = TA.analyze(bars_dicts(prior + [today_bar]), None, pace)
            if tech["bull"] < 3 or (tech["rsi"] is not None and tech["rsi"] > 80):
                return None
        return i, price, lo
    return None


LADDER = {"pct": [(0.10, 0.40), (0.20, 0.20), (0.30, 0.20)], "trail": 0.10, "cap": 0.50}


def simulate(bars, i0, fill, or_low, p, daily_rows, idx):
    """Returns (R multiple, dollars) for one trade."""
    cost = p["cost"]
    entry = fill * (1 + cost)
    stop = min(max(or_low, entry * (1 - STOP_RANGE[1])), entry * (1 - STOP_RANGE[0]))
    risk = entry - stop
    shares = math.floor(min(RISK_PCT * EQUITY / risk, MAX_POS_PCT * EQUITY / entry))
    if shares < 1:
        return None
    left = 1.0          # fraction of the position still open
    pnl = 0.0           # per share of the original size
    stage, peak = 0, entry
    exit_style = p["exit"]
    target = entry + {"1R": 1, "1.5R": 1.5, "2R": 2, "3R": 3}.get(exit_style, 0) * risk

    def out(px, frac):
        nonlocal left, pnl
        pnl += frac * (px * (1 - cost) - entry)
        left -= frac

    path = [b for b in bars[i0 + 1:]]
    days_after = []
    if p["overnight"]:
        days_after = daily_rows[idx + 1: idx + 1 + 6]
    for b in path + [None] + days_after:
        if b is None:      # end of the entry day
            if not p["overnight"]:
                break
            continue
        o, h, l, c = b[1], b[2], b[3], b[4]
        intraday = len(b[0]) > 10
        if intraday and hm(b[0]) > EOD and not p["overnight"]:
            break
        if o <= stop:
            out(o, left)
            break
        if l <= stop:
            out(stop, left)
            break
        if exit_style == "ladder":
            while stage < 3 and h >= entry * (1 + LADDER["pct"][stage][0]):
                lvl = entry * (1 + LADDER["pct"][stage][0])
                out(lvl, LADDER["pct"][stage][1])
                stage += 1
                stop = max(stop, entry if stage == 1 else entry * (1 + LADDER["pct"][stage - 2][0]))
            peak = max(peak, h)
            if h >= entry * (1 + LADDER["cap"]):
                out(entry * (1 + LADDER["cap"]), left)
                break
            if stage >= 3:
                stop = max(stop, peak * (1 - LADDER["trail"]))
        elif exit_style in ("1R", "1.5R", "2R", "3R"):
            if h >= target:
                out(max(target, o), left)
                break
        elif exit_style == "be_after_1R":
            if h >= entry + risk:
                stop = max(stop, entry)
        elif exit_style == "trail_1R":
            peak = max(peak, h)
            if peak >= entry + risk:
                stop = max(stop, peak - risk)
        if intraday and not p["overnight"] and hm(b[0]) == EOD:
            out(c, left)
            break
    if left > 1e-9:
        last = (days_after[-1][4] if p["overnight"] and days_after else
                next((b[4] for b in reversed(path) if hm(b[0]) <= EOD), fill))
        out(last, left)
    return pnl / risk, pnl * shares


GRID = {
    "source": ["all", "gappers", "closers"],
    "min_gap": [0.04, 0.08],
    "or_min": [5, 15, 30],
    "last_entry": ["10:30", "11:30", "14:30"],
    "pace": [2.0, 3.0],
    "max_ext": [0.03],
    "ta": [True, False],
    "exit": ["ladder", "1R", "2R", "3R", "trail_1R", "be_after_1R", "eod"],
    "overnight": [False],
    "cost": [0.003],
}
LIVE = {"source": "all", "min_gap": 0.04, "or_min": 30, "last_entry": "14:30", "pace": 2.0, "max_ext": 0.03,
        "ta": True, "exit": "ladder", "overnight": True, "cost": 0.003}


EXITS = ["ladder", "1R", "2R", "3R", "trail_1R", "be_after_1R", "eod"]


def run(bundle: dict, p: dict, exits: list[str] | None = None) -> dict[str, list[dict]]:
    """Trades for one set of entry rules, simulated under each exit style. p['exit'] is ignored
    unless exits is None."""
    exits = exits or [p["exit"]]
    daily = bundle["mom_daily"]
    by_day = _by_day(bundle)
    out = {e: [] for e in exits}
    for day in sorted(by_day):
        for sym, rec, idx in pick_names(by_day[day], daily, day, p["source"], p["min_gap"]):
            bars = rec["bars"]
            e = find_entry(bars, daily[sym], idx, p)
            if not e:
                continue
            for ex in exits:
                res = simulate(bars, e[0], e[1], e[2], {**p, "exit": ex}, daily[sym], idx)
                if res:
                    out[ex].append({"day": day, "sym": sym, "r": round(res[0], 3), "usd": round(res[1], 2),
                                    "src": rec["src"], "t": hm(bars[e[0]][0])})
    return out


_CACHE = {}


def _by_day(bundle):
    if id(bundle) not in _CACHE:
        by_day: dict[str, list] = {}
        for key, rec in bundle["mom_bars"].items():
            sym, day = key.split("|")
            by_day.setdefault(day, []).append((sym, rec))
        _CACHE[id(bundle)] = by_day
    return _CACHE[id(bundle)]


def grid(bundle: dict) -> list[dict]:
    keys = [k for k in GRID if k != "exit"]
    rows = []
    for combo in itertools.product(*(GRID[k] for k in keys)):
        p = dict(zip(keys, combo))
        if p["source"] == "closers" and p["min_gap"] != 0.04:
            continue
        for ex, tr in run(bundle, p, EXITS).items():
            rows.append({"params": {**p, "exit": ex}, **score(tr)})
    return rows
