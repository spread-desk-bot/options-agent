"""SPY / QQQ same-day ($1-wide debit spread) backtest with filters from several timeframes.

Signal: a 5-minute bar closes outside the opening range, on the VWAP side, inside the entry
window, and agrees with the chosen trend filter (daily, 15-minute, or both).

Spread prices: Tradier's real 5-minute option bars when it served them (last trade at or before
the bar close for each leg), otherwise Black-Scholes off the prior VIX close. Every result says
which. Entry pays FILL over the value, exits get FILL under it. Strike choice matches the bot:
start at the money and step out until the debit is at most 60% of the width.
"""
from __future__ import annotations

import bisect
import itertools
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import ta as TA  # noqa: E402
from backtest.common import bars_dicts, score  # noqa: E402

WIDTH = 1.0
MAX_DEBIT = 0.60
FILL = 0.02


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, sig, kind):
    if T <= 0 or sig <= 0:
        return max(0.0, S - K) if kind == "C" else max(0.0, K - S)
    d1 = (math.log(S / K) + 0.5 * sig * sig * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    if kind == "C":
        return S * ncdf(d1) - K * ncdf(d2)
    return K * ncdf(-d2) - S * ncdf(-d1)


def hm(t):
    return t[11:16]


def mins(t):
    return int(t[11:13]) * 60 + int(t[14:16])


class Pricer:
    """Spread value at a bar close: real option bars if available for both legs, else the model."""

    def __init__(self, opts_day: dict | None, sigma: float, use_real: bool, extra_days: float = 0.0):
        self.sig = sigma
        self.extra = extra_days * 390
        self.real = {}
        if opts_day and use_real:
            for k, rows in opts_day.items():
                self.real[k] = ([r[0] for r in rows], [r[4] for r in rows])
        self.used_real = 0
        self.used_model = 0

    def leg(self, kind, K, t, S):
        rec = self.real.get(f"{kind}{int(K)}")
        if rec:
            i = bisect.bisect_right(rec[0], t) - 1
            if i >= 0 and mins(t) - mins(rec[0][i]) <= 15:
                return rec[1][i], True
        T = (max(16 * 60 - (mins(t) + 5), 0) + self.extra) / (390 * 252)
        return bs(S, K, T, self.sig, kind), False

    def single(self, bull, K, t, S):
        v, real = self.leg("C" if bull else "P", K, t, S)
        if real:
            self.used_real += 1
        else:
            self.used_model += 1
        return v

    def spread(self, bull, K, t, S):
        kind = "C" if bull else "P"
        K2 = K + WIDTH if bull else K - WIDTH
        a, ra = self.leg(kind, K, t, S)
        b, rb = self.leg(kind, K2, t, S)
        if ra and rb:
            self.used_real += 1
        else:
            # never mix one real leg with one model leg
            T = (max(16 * 60 - (mins(t) + 5), 0) + self.extra) / (390 * 252)
            a, b = bs(S, K, T, self.sig, kind), bs(S, K2, T, self.sig, kind)
            self.used_model += 1
        return min(max(a - b, 0.0), WIDTH)


def ema(xs, n):
    if not xs:
        return []
    k = 2 / (n + 1)
    out = [xs[0]]
    for x in xs[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


_CTX = {}


def day_context(daily, day):
    key = (id(daily), day)
    if key not in _CTX:
        _CTX[key] = _day_context(daily, day)
    return _CTX[key]


def _day_context(daily, day):
    idx = next((i for i, r in enumerate(daily) if r[0] == day), None)
    if idx is None or idx < 60:
        return None
    prior = daily[max(0, idx - 400):idx]
    closes = [r[4] for r in prior]
    ta = TA.analyze(bars_dicts(prior))
    s20 = sum(closes[-20:]) / 20
    return {"ta_bias": ta["bias"], "sma20_up": closes[-1] > s20, "prev_close": closes[-1]}


def trend_ok(bull, flt, ctx, ema15_up):
    if flt == "none":
        return True
    if flt == "daily_ta":           # the bot today: anything but the opposite bias
        return ctx["ta_bias"] != ("bearish" if bull else "bullish")
    if flt == "daily_sma20":
        return ctx["sma20_up"] == bull
    if flt == "15m_ema":
        return ema15_up is not None and ema15_up == bull
    if flt == "daily+15m":
        return ctx["sma20_up"] == bull and ema15_up is not None and ema15_up == bull
    if flt == "fade":               # the opposite: fade the break
        return True
    raise ValueError(flt)


def trades_for_day(sym, day, b5, b15, ctx, opts_day, sigma, p, extra_days=0.0, levels=None):
    or_end = 9 * 60 + 30 + p["or_min"]
    early = [b for b in b5 if mins(b[0]) < or_end]
    if len(early) < p["or_min"] // 5:
        return [], (0, 0)
    hi, lo = max(b[2] for b in early), min(b[3] for b in early)
    pr = Pricer(opts_day, sigma, p["real"], extra_days)
    single = p.get("instrument") == "long"

    def value(tr, t, S):
        return pr.single(tr["bull"], tr["K"], t, S) if single else pr.spread(tr["bull"], tr["K"], t, S)
    # 15-minute EMA(20) direction as of each time, using finished 15m bars only
    e15 = ema([b[4] for b in b15], 20) if b15 else []
    t15 = [(b[0][:10], mins(b[0]) + 15) for b in b15]    # (date, minute the bar finished)
    w0, w1 = mins("0000-00-00 " + p["window"][0]), mins("0000-00-00 " + p["window"][1])
    pv = v = 0.0
    out, open_tr, taken = [], None, 0
    levels = levels or []
    sh = sl = None                 # regular-session high/low before the current bar
    prev_close = None
    first_break_blocked = None
    for i, b in enumerate(b5):
        if i:
            sh = max(sh, b5[i - 1][2]) if sh is not None else b5[i - 1][2]
            sl = min(sl, b5[i - 1][3]) if sl is not None else b5[i - 1][3]
            prev_close = b5[i - 1][4]
        typ = (b[2] + b[3] + b[4]) / 3
        pv += typ * max(b[5], 1)
        v += max(b[5], 1)
        vwap = pv / v
        tclose = mins(b[0]) + 5
        S = b[4]
        if open_tr:
            val = value(open_tr, b[0], S)
            pnl = val - FILL - open_tr["debit"]
            open_tr["mfe"] = max(open_tr.get("mfe", -9), pnl / open_tr["debit"])
            reason = None
            lad = p.get("ladder")         # [(gain as a share of the debit, fraction of the original to sell), ...]
            if lad:
                st = open_tr.setdefault("st", 0)
                open_tr.setdefault("banked", 0.0)
                open_tr.setdefault("left", 1.0)
                while st < len(lad) and pnl >= lad[st][0] * open_tr["debit"]:
                    open_tr["banked"] += lad[st][1] * pnl
                    open_tr["left"] -= lad[st][1]
                    st += 1
                open_tr["st"] = st
                floor = None if st == 0 else (0.0 if st == 1 else lad[st - 2][0])
                if floor is not None and pnl <= floor * open_tr["debit"]:
                    reason = "ladder stop"
                    pnl = open_tr["banked"] + open_tr["left"] * pnl
                    out.append({"day": day, "sym": sym, "bull": open_tr["bull"], "t": open_tr["t"],
                                "r": round(pnl / open_tr["debit"], 3), "usd": round(100 * pnl, 2), "why": reason,
                                "debit": round(open_tr["debit"], 2)})
                    open_tr = None
                    continue
            part = p.get("partial")       # (fraction to sell, gain as a share of the debit)
            if part and not open_tr.get("tp1") and pnl >= part[1] * open_tr["debit"]:
                open_tr["tp1"] = True
                open_tr["banked"] = part[0] * pnl
                open_tr["left"] = 1 - part[0]
            stop_lvl = 0.0 if open_tr.get("tp1") else -p["stop"] * open_tr["debit"]
            if open_tr.get("tp1") and pnl <= stop_lvl:
                reason = "breakeven stop"
            elif pnl <= -p["stop"] * open_tr["debit"]:
                reason = "stop"
            elif p["target"] and pnl >= p["target"] * open_tr["debit"]:
                reason = "target"
            elif p["or_stop"] and ((open_tr["bull"] and S < hi) or (not open_tr["bull"] and S > lo)):
                reason = "back in range"
            elif p["steps"]:
                st = open_tr.setdefault("st", 0)
                lv = [0.25, 0.50, 0.75]
                while st < 3 and pnl >= lv[st] * open_tr["debit"]:
                    st += 1
                open_tr["st"] = st
                floor = [None, 0.0, 0.25, 0.50][st]
                if floor is not None and pnl <= floor * open_tr["debit"]:
                    reason = "step stop"
                if not single and val - FILL >= 0.95 * WIDTH:
                    reason = "cap"
            if tclose >= mins("0000-00-00 " + p["time_exit"]):
                reason = reason or "time"
            if reason:
                if open_tr.get("tp1") or p.get("ladder"):
                    pnl = open_tr.get("banked", 0.0) + open_tr.get("left", 1.0) * pnl
                out.append({"day": day, "sym": sym, "bull": open_tr["bull"], "t": open_tr["t"],
                            "r": round(pnl / open_tr["debit"], 3), "usd": round(100 * pnl, 2), "why": reason,
                            "debit": round(open_tr["debit"], 2), "mfe": round(open_tr.get("mfe", 0), 3)})
                open_tr = None
            continue
        if taken >= p["max_trades"] or tclose < max(or_end, w0) or tclose > w1:
            continue
        k15 = bisect.bisect_right(t15, (day, tclose)) - 1
        up15 = (b15[k15][4] > e15[k15]) if k15 >= 19 else None
        bull = None
        if p.get("entry") == "mid":
            # Midpoint bounce: with the trend, a pullback that tags the opening range midpoint and
            # closes back on the trend side.
            mid, tol = (hi + lo) / 2, p.get("mid_tol", 0.1) * (hi - lo)
            for want in (True, False):
                if not trend_ok(want, p["filter"], ctx, up15) or p["filter"] == "none" and False:
                    continue
                if want and prev_close is not None and prev_close > mid and b[3] <= mid + tol and S > mid \
                        and (not p.get("mid_vwap") or S > vwap):
                    bull = True
                    break
                if not want and prev_close is not None and prev_close < mid and b[2] >= mid - tol and S < mid \
                        and (not p.get("mid_vwap") or S < vwap):
                    bull = False
                    break
            if bull is None:
                continue
        else:
            if p.get("touch"):
                # What the live bot did before Dec 23: trigger on any trade past the range,
                # without waiting for the 5-minute bar to close there.
                if b[2] > hi and b[2] > vwap:
                    bull = True
                elif b[3] < lo and b[3] < vwap:
                    bull = False
            elif S > hi and S > vwap:
                bull = True
            elif S < lo and S < vwap:
                bull = False
            if bull is None or not trend_ok(bull, p["filter"], ctx, up15):
                continue
            rule = p.get("lvl_rule")
            if rule and levels:
                d = p.get("lvl_d", 0.5) * (hi - lo)
                if bull:
                    near = [L for L in levels if (sh is None or L > sh) and S < L <= S + d]
                else:
                    near = [L for L in levels if (sl is None or L < sl) and S - d <= L < S]
                if near:
                    if rule == "skip_day" and first_break_blocked is None:
                        first_break_blocked = True
                    continue
                if rule == "skip_day" and first_break_blocked:
                    continue
                first_break_blocked = False
        if p["filter"] == "fade":
            bull = not bull
        # strike: at the money, step out until the debit fits
        atm = round(S)
        chosen = None
        if single:
            off = p.get("otm", 0)
            if p.get("max_cost"):      # step out of the money until it fits the budget
                for k in range(0, 12):
                    K = atm + k if bull else atm - k
                    val = pr.single(bull, K, b[0], S)
                    if 0.10 <= val <= p["max_cost"]:
                        chosen = (K, val)
                        break
            else:
                K = atm + off if bull else atm - off
                val = pr.single(bull, K, b[0], S)
                if val >= 0.10:
                    chosen = (K, val)
        else:
            for step in range(6):
                K = atm + step if bull else atm - step
                val = pr.spread(bull, K, b[0], S)
                if 0.05 < val <= MAX_DEBIT * WIDTH:
                    chosen = (K, val)
                    break
        if not chosen:
            continue
        taken += 1
        open_tr = {"bull": bull, "K": chosen[0], "debit": chosen[1] + FILL, "t": hm(b[0])}
    if open_tr:   # data ended early: close at the last value
        b = b5[-1]
        val = value(open_tr, b[0], b[4])
        pnl = val - FILL - open_tr["debit"]
        out.append({"day": day, "sym": sym, "bull": open_tr["bull"], "t": open_tr["t"],
                    "r": round(pnl / open_tr["debit"], 3), "usd": round(100 * pnl, 2), "why": "end",
                    "debit": round(open_tr["debit"], 2)})
    return out, (pr.used_real, pr.used_model)


GRID = {
    "or_min": [5, 15, 30],
    "window": [("09:35", "11:00"), ("10:00", "11:30"), ("10:00", "13:30"), ("10:00", "15:00")],
    "instrument": ["spread", "long"],
    "filter": ["none", "daily_ta", "daily_sma20", "15m_ema", "daily+15m", "fade"],
    "exit": ["50/50", "50/100", "30/60", "50/none", "or_stop", "steps"],
    "max_trades": [1, 2],
    "time_exit": ["15:30"],
    "real": [True],
}
EXIT_MAP = {"50/50": (0.5, 0.5, False, False), "50/100": (0.5, 1.0, False, False),
            "30/60": (0.3, 0.6, False, False), "50/none": (0.5, None, False, False),
            "or_stop": (0.5, 1.0, True, False), "steps": (0.5, None, False, True)}
LIVE = {"instrument": "spread", "or_min": 30, "window": ("10:00", "13:30"), "filter": "daily_ta", "exit": "50/50", "max_trades": 2,
        "time_exit": "15:30", "real": True}


VOL_MULT = {"SPY": 1.0, "QQQ": 1.25, "IWM": 1.35, "DIA": 1.0, "XLK": 1.3, "XLF": 1.15, "XLE": 1.35}
SAME_DAY = {"SPY", "QQQ", "IWM"}   # daily expirations; the others use a 2-day-out contract in the model


def run(bundle, sym, p):
    st, tg, ors, steps = EXIT_MAP[p["exit"]]
    p = {**p, "stop": st, "target": tg, "or_stop": ors, "steps": steps}
    daily = bundle["daily"][sym]
    vix = {r[0]: r[4] for r in bundle["daily"].get("VIX", [])}
    vdays = sorted(vix)
    five = bundle["intraday"][sym]["5min"]
    fifteen = bundle["intraday"][sym].get("15min", {})
    opts = bundle.get("options", {}).get(sym, {})
    trades, used = [], [0, 0]
    for day in sorted(five):
        ctx = day_context(daily, day)
        if not ctx:
            continue
        j = bisect.bisect_left(vdays, day) - 1
        v = vix[vdays[j]] if j >= 0 else 18.0
        if sym in VOL_MULT:
            sigma = (v / 100) * VOL_MULT[sym]
        else:   # single stocks: 20-day realized volatility x 1.15 (implied usually sits a bit above)
            idx = next((k for k, r in enumerate(daily) if r[0] == day), None)
            if idx is None or idx < 21:
                continue
            rets = [math.log(daily[k][4] / daily[k - 1][4]) for k in range(idx - 20, idx)]
            mu = sum(rets) / 20
            sigma = 1.15 * math.sqrt(sum((x - mu) ** 2 for x in rets) / 19 * 252)
        # 15m bars: today's plus the previous days' (for a warm EMA)
        prev15 = [d for d in sorted(fifteen) if d < day][-2:]
        b15 = sum((fifteen[d] for d in prev15), []) + fifteen.get(day, [])
        if b15 and not fifteen.get(day):
            b15 = []
        tr, (r_, m_) = trades_for_day(sym, day, five[day], b15, ctx, opts.get(day), sigma, p,
                                      0.0 if sym in SAME_DAY else 2.0,
                                      (bundle.get("levels") or {}).get(sym, {}).get(day))
        trades += tr
        used[0] += r_
        used[1] += m_
    return trades, used


def grid(bundle, sym):
    keys = list(GRID)
    rows = []
    for combo in itertools.product(*(GRID[k] for k in keys)):
        p = dict(zip(keys, combo))
        tr, used = run(bundle, sym, p)
        rows.append({"params": {**p, "window": "-".join(p["window"])}, "real_share":
                     round(used[0] / max(sum(used), 1), 2), **score(tr)})
    return rows
