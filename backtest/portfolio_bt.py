"""Whole-account backtest of the SPY/QQQ opening range breakout (ORB) trades.

The other backtests score one trade at a time. This one runs the account: every signal opens the
spread, the SPY call/put and the 3x ETF trade together, sized off the account balance, so it shows
what several positions on the same move do to a day and to the drawdown.

Signal (same as the live bot): a finished 5-minute bar closes past the 9:30-10:00 range, on the
VWAP side, with the 15-minute close on the same side of its 20 EMA and the daily close on the same
side of its 20-day average. SPY 10:00-15:00, QQQ 10:00-11:30, one signal per ticker per day.

Prices: options from Black-Scholes off the prior VIX close (Tradier has no history of expired
option prices), $0.02 paid on every fill each way. 3x ETFs as three times the index move from the
entry. Exits are checked on 5-minute closes.
"""
from __future__ import annotations

import bisect
import math
import pickle
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.zdte_bt import Pricer, day_context, ema, mins, VOL_MULT  # noqa: E402

FILL = 0.02
WIDTH = 1.0
WINDOWS = {"SPY": (600, 900), "QQQ": (600, 690)}     # minutes after midnight, entry bar close
TIME_EXIT = 930                                       # 3:30 PM
STOP = {"SPY": 0.30, "QQQ": 0.50}
ETF_SLIP = 0.0005
FILTER = "daily+15m"                                  # trend filter: daily+15m, daily, 15m, none
MAX_DEBIT = 0.60                                      # first strike from the money priced under this


# ---------------------------------------------------------------- signals and price paths
def load_days(paths):
    """Merge bundles: later bundles win for days they hold in full."""
    days = {}
    for path in paths:
        b = pickle.load(open(path, "rb"))
        vix = {r[0]: r[4] for r in b["daily"].get("VIX", [])}
        for sym in ("SPY", "QQQ"):
            five = b["intraday"][sym]["5min"]
            fifteen = b["intraday"][sym].get("15min", {})
            for day, bars in five.items():
                if len(bars) < 70:          # partial day in the pull
                    continue
                ctx = day_context(b["daily"][sym], day)
                if not ctx:
                    continue
                vd = sorted(d for d in vix if d < day)
                v = vix[vd[-1]] if vd else 18.0
                prev15 = [d for d in sorted(fifteen) if d < day][-2:]
                b15 = sum((fifteen[d] for d in prev15), []) + fifteen.get(day, [])
                if not fifteen.get(day):
                    b15 = []
                days.setdefault(day, {})[sym] = {"b5": bars, "b15": b15, "ctx": ctx,
                                                 "sigma": v / 100 * VOL_MULT[sym]}
    return {d: v for d, v in sorted(days.items()) if len(v) == 2}


def find_signal(sym, d):
    b5, b15, ctx = d["b5"], d["b15"], d["ctx"]
    early = [b for b in b5 if mins(b[0]) < 600]
    if len(early) < 6:
        return None
    hi, lo = max(b[2] for b in early), min(b[3] for b in early)
    e15 = ema([b[4] for b in b15], 20) if b15 else []
    t15 = [(b[0][:10], mins(b[0]) + 15) for b in b15]
    day = b5[0][0][:10]
    pv = v = 0.0
    w0, w1 = WINDOWS[sym]
    for i, b in enumerate(b5):
        typ = (b[2] + b[3] + b[4]) / 3
        pv += typ * max(b[5], 1)
        v += max(b[5], 1)
        vwap = pv / v
        tclose = mins(b[0]) + 5
        if tclose < w0 or tclose > w1:
            continue
        S = b[4]
        bull = True if (S > hi and S > vwap) else False if (S < lo and S < vwap) else None
        if bull is None:
            continue
        k = bisect.bisect_right(t15, (day, tclose)) - 1
        up15 = (b15[k][4] > e15[k]) if k >= 19 else None
        need15 = FILTER in ("daily+15m", "15m")
        needd = FILTER in ("daily+15m", "daily")
        if need15 and (up15 is None or up15 != bull):
            continue
        if needd and ctx["sma20_up"] != bull:
            continue
        return {"sym": sym, "i": i, "bull": bull, "S0": S, "t": tclose}
    return None


# ---------------------------------------------------------------- vehicles
class Spread:
    kind = "spread"

    def __init__(self, sig, pr, b5, budget, exit_rule):
        self.sig, self.pr, self.b5, self.rule = sig, pr, b5, exit_rule
        bull, S, t = sig["bull"], sig["S0"], b5[sig["i"]][0]
        self.K = None
        atm = round(S)
        for step in range(10):
            K = atm + step if bull else atm - step
            val = pr.spread(bull, K, t, S)
            if 0.05 < val <= MAX_DEBIT:
                self.K, self.debit = K, val + FILL
                break
        self.qty = int(budget // (self.debit * 100)) if self.K is not None else 0
        self.orig = self.qty
        self.max_loss = self.qty * self.debit * 100
        self.stop = -STOP[sig["sym"]]
        self.stage = 0
        self.banked = 0.0
        self.open = self.qty > 0
        self.mfe = -9

    def value(self, b):
        return self.pr.spread(self.sig["bull"], self.K, b[0], b[4])

    def _sell(self, n, px):
        n = min(n, self.qty)
        self.banked += n * (px - self.debit) * 100
        self.qty -= n

    def step(self, b, tclose):
        px = self.value(b) - FILL
        g = (px - self.debit) / self.debit
        self.mfe = max(self.mfe, g)
        rule = self.rule
        if isinstance(rule, tuple):         # ("tp", gain, share to sell, move stop to breakeven)
            _, lvl, frac, be = rule
            if self.stage == 0 and g >= lvl:
                n = self.qty if frac >= 1 else max(1, round(self.qty * frac)) if self.qty >= 2 else self.qty
                self._sell(n, px)
                self.stage = 1
                if be:
                    self.stop = 0.0
        elif rule == "current":
            if self.stage == 0 and g >= 1.0:
                n = self.qty
                self._sell(n // 3 if n >= 3 else (1 if n == 2 else 0), px)
                self.stage, self.stop = 1, 0.0
        elif rule in ("kaufA", "kaufB", "kaufA1"):
            # 1/3 at +30%, 1/3 at +70%, last third runs. A: stop to breakeven after the 2nd sale.
            # A1: stop to breakeven after the 1st sale. B: stop never moves.
            for lvl in ((0.30, 0.70)[self.stage:] if self.stage < 2 else ()):
                if g < lvl:
                    break
                n0 = self.orig
                if self.stage == 0:
                    n = max(1, n0 // 3) if n0 >= 2 else 0
                else:
                    n = max(1, (self.qty) // 2) if self.qty >= 2 else (1 if n0 == 1 else 0)
                self._sell(n, px)
                self.stage += 1
                if rule == "kaufA" and self.stage == 2:
                    self.stop = 0.0
                if rule == "kaufA1" and self.stage == 1:
                    self.stop = 0.0
        elif rule == "half50":
            if self.stage == 0 and g >= 0.5:
                self._sell(self.qty // 2 if self.qty >= 2 else self.qty, px)
                self.stage, self.stop = 1, 0.0
        if self.qty == 0:
            self.open = False
            return
        cap = 0.95 * (WIDTH - self.debit) / self.debit
        if g <= self.stop or g >= cap or tclose >= TIME_EXIT:
            self._sell(self.qty, px)
            self.open = False

    def pnl_now(self, b):
        return self.banked + self.qty * (self.value(b) - FILL - self.debit) * 100


class Single:
    kind = "call"

    def __init__(self, sig, pr, b5, budget, exit_rule):
        self.sig, self.pr, self.rule = sig, pr, exit_rule
        bull, S, t = sig["bull"], sig["S0"], b5[sig["i"]][0]
        self.K, self.qty = None, 0
        atm = round(S)
        for k in range(5):
            K = atm + k if bull else atm - k
            val = pr.single(bull, K, t, S)
            ask = val + FILL
            if ask * 100 > budget:
                continue
            if val < 0.30:
                break
            self.K, self.debit = K, ask
            self.qty = max(1, min(4, int(budget // (ask * 100))))
            break
        self.orig = self.qty
        self.max_loss = self.qty * self.debit * 100 if self.qty else 0
        self.stop, self.stage, self.banked = -0.5, 0, 0.0
        self.mfe = -9
        self.open = self.qty > 0

    def value(self, b):
        return self.pr.single(self.sig["bull"], self.K, b[0], b[4])

    def _sell(self, n, px):
        n = min(n, self.qty)
        self.banked += n * (px - self.debit) * 100
        self.qty -= n

    def step(self, b, tclose):
        px = self.value(b) - FILL
        g = (px - self.debit) / self.debit
        self.mfe = max(self.mfe, g)
        lvl, frac, be = (0.5, 0.5, True) if not isinstance(self.rule, tuple) else self.rule[1:]
        if self.stage == 0 and g >= lvl:
            n = self.qty if frac >= 1 else max(1, round(self.qty * frac)) if self.qty >= 2 else self.qty
            self._sell(n, px)
            self.stage = 1
            if be:
                self.stop = 0.0
        if self.qty == 0:
            self.open = False
            return
        if g <= self.stop or tclose >= TIME_EXIT:
            self._sell(self.qty, px)
            self.open = False

    def pnl_now(self, b):
        return self.banked + self.qty * (self.value(b) - FILL - self.debit) * 100


class Lev:
    kind = "etf"

    def __init__(self, sig, pr, b5, value_cap, risk_cap):
        self.sig = sig
        self.val = max(0.0, min(value_cap, risk_cap / 0.03))
        self.max_loss = self.val * 0.03
        self.banked = 0.0
        self.open = self.val >= 20
        self.qty = 1 if self.open else 0
        self.sgn = 1 if sig["bull"] else -1

    def ret(self, S):
        return 3 * self.sgn * (S / self.sig["S0"] - 1)

    def step(self, b, tclose):
        worst = b[3] if self.sgn > 0 else b[2]
        if self.ret(worst) <= -0.03:
            self.banked = self.val * (-0.03 - ETF_SLIP)
            self.open = False
        elif self.ret(b[4]) >= 0.50 or tclose >= TIME_EXIT:
            self.banked = self.val * (self.ret(b[4]) - ETF_SLIP)
            self.open = False

    def pnl_now(self, b):
        return self.banked if not self.open else self.val * (self.ret(b[4]) - ETF_SLIP)


# ---------------------------------------------------------------- rule sets
CURRENT = {"name": "Current rules", "spread_pct": 0.32, "call_pct": 0.30, "etf_value_pct": 0.50,
           "total": 0.65, "max_open": None, "max_sameday": None, "signal": None, "same_dir": None,
           "day_stop": None, "vehicles": ("spread", "call", "etf"), "exit": "current"}


def rules(**kw):
    return {**CURRENT, **kw}


# ---------------------------------------------------------------- the account
def run_account(days, R, start=500.0, keep=False):
    eq = start
    out_days, trades = [], []
    for day, dd in days.items():
        sigs = {s: find_signal(s, dd[s]) for s in ("SPY", "QQQ")}
        prs = {s: Pricer(None, dd[s]["sigma"], False) for s in ("SPY", "QQQ")}
        start_eq = eq
        realized = 0.0
        open_pos, closed = [], []
        peak_risk = 0.0
        n_bars = min(len(dd["SPY"]["b5"]), len(dd["QQQ"]["b5"]))
        intraday_low = 0.0
        stopped = False
        for i in range(n_bars):
            bars = {s: dd[s]["b5"][i] for s in ("SPY", "QQQ")}
            tclose = mins(bars["SPY"][0]) + 5
            for p in list(open_pos):
                p.step(bars[p.sig["sym"]], tclose)
                if not p.open:
                    open_pos.remove(p)
                    closed.append(p)
                    realized += p.banked
            day_pnl = realized + sum(p.pnl_now(bars[p.sig["sym"]]) for p in open_pos)
            intraday_low = min(intraday_low, day_pnl)
            if R["day_stop"] and day_pnl <= -R["day_stop"] * start_eq:
                stopped = True
            for s in ("SPY", "QQQ"):
                sg = sigs[s]
                if not sg or sg["i"] != i or stopped:
                    continue
                book = start_eq + realized
                used = sum(p.max_loss for p in open_pos)
                room = max(0.0, R["total"] * book - used)
                if R["same_dir"]:
                    same = sum(p.max_loss for p in open_pos if p.sig["bull"] == sg["bull"])
                    room = min(room, max(0.0, R["same_dir"] * book - same))
                sig_left = R["signal"] * book if R["signal"] else 1e9
                b5 = dd[s]["b5"]
                for veh in R["vehicles"]:
                    if R["max_open"] and len(open_pos) >= R["max_open"]:
                        break
                    if R["max_sameday"] and len(open_pos) >= R["max_sameday"]:
                        break
                    cap = min(room, sig_left)
                    if veh == "spread":
                        p = Spread(sg, prs[s], b5, min(R["spread_pct"] * book, cap), R["exit"])
                    elif veh == "call":
                        if s != "SPY":
                            continue
                        p = Single(sg, prs[s], b5, min(R["call_pct"] * book, cap), R["exit"])
                    else:
                        p = Lev(sg, prs[s], b5, R["etf_value_pct"] * book, cap)
                    if not p.open:
                        continue
                    open_pos.append(p)
                    room -= p.max_loss
                    sig_left -= p.max_loss
            peak_risk = max(peak_risk, sum(p.max_loss for p in open_pos))
        b_last = {s: dd[s]["b5"][n_bars - 1] for s in ("SPY", "QQQ")}
        for p in open_pos:          # should not happen (3:30 exit), but close anything left
            realized += p.pnl_now(b_last[p.sig["sym"]])
            closed.append(p)
        eq = start_eq + realized
        out_days.append({"day": day, "pnl": realized, "ret": realized / start_eq, "eq": eq,
                         "n": len(closed), "peak_risk_pct": peak_risk / start_eq,
                         "low_pct": intraday_low / start_eq})
        if keep:
            for p in closed:
                trades.append({"day": day, "sym": p.sig["sym"], "kind": p.kind, "bull": p.sig["bull"],
                               "pnl": round(p.banked if p.kind == "etf" else p.banked, 2),
                               "risk": round(p.max_loss, 2), "mfe": getattr(p, "mfe", None)})
    return out_days, trades


def stats(dd, start=500.0):
    eqs = [start] + [d["eq"] for d in dd]
    peak, mdd = eqs[0], 0.0
    for e in eqs:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    traded = [d for d in dd if d["n"]]
    return {"final": round(eqs[-1], 2), "ret_pct": round(100 * (eqs[-1] / start - 1), 1),
            "trade_days": len(traded), "win_days": sum(d["pnl"] > 0 for d in traded),
            "worst_day_pct": round(100 * min(d["ret"] for d in dd), 1),
            "worst_intraday_pct": round(100 * min(d["low_pct"] for d in dd), 1),
            "best_day_pct": round(100 * max(d["ret"] for d in dd), 1),
            "max_dd_pct": round(100 * mdd, 1),
            "peak_risk_pct": round(100 * max(d["peak_risk_pct"] for d in dd), 0)}


def bootstrap(dd, n_days=126, runs=20000, seed=7):
    """Draw 6-month paths from the backtest's days (each day's % return), with replacement."""
    rnd = random.Random(seed)
    rets = [d["ret"] for d in dd]
    finals, dds, ruin = [], [], 0
    for _ in range(runs):
        e, peak, mdd = 1.0, 1.0, 0.0
        for _ in range(n_days):
            e *= 1 + rnd.choice(rets)
            peak = max(peak, e)
            mdd = max(mdd, 1 - e / peak)
        finals.append(e)
        dds.append(mdd)
        ruin += mdd >= 0.40
    finals.sort()
    dds.sort()
    q = lambda xs, f: xs[int(f * (len(xs) - 1))]
    return {"median_x": round(q(finals, 0.5), 2), "p05_x": round(q(finals, 0.05), 2),
            "p95_x": round(q(finals, 0.95), 2), "median_dd": round(100 * q(dds, 0.5), 0),
            "p95_dd": round(100 * q(dds, 0.95), 0), "p_dd40": round(100 * ruin / runs, 1),
            "p_double": round(100 * sum(f >= 2 for f in finals) / runs, 1)}
