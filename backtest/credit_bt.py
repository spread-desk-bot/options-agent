"""Credit spreads under specific conditions: oversold / overbought, high VIX, uptrend / downtrend.

Model: Black-Scholes with the VIX close as volatility for SPY (realized x 1.2 for others), with a
simple skew option: out-of-the-money puts priced richer than the VIX, calls cheaper, the way real
index options trade. Fill cost 3% of the width round trip. Results are per $1 of max loss (risk).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.common import score  # noqa: E402
from backtest.swing_bt import rsi, vol_series  # noqa: E402
from backtest.zdte_bt import bs  # noqa: E402


def credit(rows, vols, i, side, z=0.67, width_pct=0.02, dte=30, take=0.5, stop_mult=1.0, hold=15, skew=True):
    """side 'put' = bullish bull put spread, 'call' = bearish bear call spread."""
    S, sig = rows[i][4], vols[i]
    T0 = dte / 365
    if side == "put":
        Ks = S * math.exp(-z * sig * math.sqrt(T0)); Kl = Ks * (1 - width_pct); kind = "P"
        adj_s, adj_l = (1.10, 1.18) if skew else (1, 1)
    else:
        Ks = S * math.exp(z * sig * math.sqrt(T0)); Kl = Ks * (1 + width_pct); kind = "C"
        adj_s, adj_l = (0.92, 0.88) if skew else (1, 1)
    width = abs(Ks - Kl)
    cost = 0.03 * width

    def val(j):
        T = max(dte - (j - i) * 1.4, 0.01) / 365
        v = vols[j]
        return bs(rows[j][4], Ks, T, v * adj_s, kind) - bs(rows[j][4], Kl, T, v * adj_l, kind)

    cr = val(i) - cost / 2
    if cr <= 0.05 * width:
        return None
    risk = width - cr
    for j in range(i + 1, min(i + 1 + hold, len(rows))):
        v = val(j) + cost / 2
        pnl = cr - v
        if pnl >= take * cr or pnl <= -stop_mult * cr or j == i + hold:
            return pnl / risk, pnl / risk * 100, cr / width
    return None


def conditions(rows, vix=None):
    c = [r[4] for r in rows]
    out = {}
    for i in range(210, len(rows) - 1):
        x = c[:i + 1]
        s200 = sum(x[-200:]) / 200
        s50 = sum(x[-50:]) / 50
        r2, r14 = rsi(x, 2), rsi(x, 14)
        up = x[-1] > s200
        v = vix.get(rows[i][0]) if vix else None
        vavg = None
        if vix:
            past = [vix.get(rows[k][0]) for k in range(i - 10, i)]
            past = [p for p in past if p]
            vavg = sum(past) / len(past) if past else None
        f = {"every_day": True,
             "oversold_rsi2<10": r2 < 10, "oversold_rsi2<5": r2 < 5, "oversold_rsi14<30": r14 < 30,
             "oversold_in_uptrend": r2 < 10 and up, "oversold_in_downtrend": r2 < 10 and not up,
             "overbought_rsi2>90": r2 > 90, "overbought_rsi14>70": r14 > 70,
             "overbought_in_downtrend": r2 > 90 and not up, "overbought_in_uptrend": r2 > 90 and up,
             "uptrend": up and x[-1] > s50, "downtrend": (not up) and x[-1] < s50}
        if v:
            f.update({"vix>25": v > 25, "vix>30": v > 30, "vix_spike": vavg and v > 1.2 * vavg,
                      "vix>25_and_oversold": v > 25 and r2 < 10, "vix<15": v < 15})
        out[i] = {k for k, ok in f.items() if ok}
    return out


def run(bundle, sym, since="2005-01-01", **kw):
    rows = [r for r in bundle["daily"][sym] if r[0] >= since]
    vix = {r[0]: r[4] for r in bundle["daily"].get("VIX", [])}
    vols = vol_series(rows, vix if sym == "SPY" else None)
    conds = conditions(rows, vix)
    res = {}
    for i, names in conds.items():
        for side in ("put", "call"):
            t = None
            for name in names:
                key = (name, side)
                if t is None:
                    t = credit(rows, vols, i, side, **kw) or False
                if t:
                    res.setdefault(key, []).append({"day": rows[i][0], "r": t[0], "usd": t[1], "cw": t[2]})
    return {f"{n}|{s}": {**score(v), "credit_to_width": round(sum(x["cw"] for x in v) / len(v), 2)}
            for (n, s), v in res.items()}
