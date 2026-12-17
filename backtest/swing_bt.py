"""Daily-chart signals for the multi-week spread sleeves, tested on long history.

For each signal: where the stock went 5, 10 and 20 trading days later (in the signal's direction),
next to the same numbers for every day (the baseline, since SPY drifts up). Then a modelled
30-day debit spread and credit spread on each signal, priced with Black-Scholes:
  - SPY uses the VIX close as the volatility for every strike (no skew, so put credits come out
    a little small compared with real prices).
  - Other tickers use 20-day realized volatility x 1.2.
Debit spread: buy at the money, sell 4% out, exit at -50%, +50% or after 15 trading days.
Credit spread: sell about a 25-delta strike, buy 2% further out, exit at +50% of the credit,
-100% of the credit, or after 15 trading days. Both pay a 3% of width round-trip fill cost.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import ta as TA  # noqa: E402
from backtest.common import bars_dicts, score  # noqa: E402
from backtest.zdte_bt import bs  # noqa: E402

DTE = 30
HOLD = 15


def rsi(closes, n):
    if len(closes) < n + 1:
        return None
    g = l = 0.0
    for a, b in zip(closes[-n - 1:-1], closes[-n:]):
        d = b - a
        g += max(d, 0)
        l += max(-d, 0)
    if l == 0:
        return 100.0
    return 100 - 100 / (1 + g / l)


def signals(rows, use_ta=True):
    """{index: {"name": direction}} using data up to and including that day's close."""
    closes = [r[4] for r in rows]
    out = {}
    for i in range(210, len(rows) - 1):
        c = closes[:i + 1]
        s50 = sum(c[-50:]) / 50
        s200 = sum(c[-200:]) / 200
        r2 = rsi(c, 2)
        sig = {}
        if r2 is not None and r2 < 10 and c[-1] > s200:
            sig["rsi2_dip_in_uptrend"] = 1
        if r2 is not None and r2 > 90 and c[-1] < s200:
            sig["rsi2_pop_in_downtrend"] = -1
        if c[-1] > s50 > s200:
            sig["trend_up_50_200"] = 1
        if c[-1] < s50 < s200:
            sig["trend_down_50_200"] = -1
        if c[-1] >= max(c[-20:]):
            sig["20d_high_breakout"] = 1
        if c[-1] <= min(c[-20:]):
            sig["20d_low_breakdown"] = -1
        if use_ta:
            ta = TA.analyze(bars_dicts(rows[max(0, i - 399):i + 1]))
            if ta["bias"] == "bullish":
                sig["bot_ta_bullish"] = 1
            elif ta["bias"] == "bearish":
                sig["bot_ta_bearish"] = -1
            elif ta["bias"] == "neutral":
                sig["bot_ta_neutral"] = 0
        sig["every_day_long"] = 1
        out[i] = sig
    return out


def vol_series(rows, vix=None):
    closes = [r[4] for r in rows]
    out = []
    for i in range(len(rows)):
        if vix and rows[i][0] in vix:
            out.append(vix[rows[i][0]] / 100)
            continue
        if i < 21:
            out.append(0.3)
            continue
        rets = [math.log(closes[j] / closes[j - 1]) for j in range(i - 19, i + 1)]
        m = sum(rets) / 20
        out.append(max(0.08, math.sqrt(sum((x - m) ** 2 for x in rets) / 19 * 252) * 1.2))
    return out


def debit_trade(rows, vols, i, d):
    S = rows[i][4]
    kind = "C" if d > 0 else "P"
    K1 = S
    K2 = S * (1.04 if d > 0 else 0.96)
    width = abs(K2 - K1)
    cost = 0.03 * width

    def val(j):
        T = max(DTE - (j - i) * 1.4, 0.5) / 365
        return bs(rows[j][4], K1, T, vols[j], kind) - bs(rows[j][4], K2, T, vols[j], kind)

    debit = val(i) + cost / 2
    for j in range(i + 1, min(i + 1 + HOLD, len(rows))):
        v = val(j) - cost / 2
        pnl = v - debit
        if pnl <= -0.5 * debit or pnl >= 0.5 * debit or j == i + HOLD:
            return pnl / debit, pnl / width
    return None


def credit_trade(rows, vols, i, d):
    S, sig = rows[i][4], vols[i]
    T0 = DTE / 365
    kind = "P" if d > 0 else "C"
    z = 0.67
    Ks = S * math.exp((-z if d > 0 else z) * sig * math.sqrt(T0))
    Kl = Ks * (0.98 if d > 0 else 1.02)
    width = abs(Ks - Kl)
    cost = 0.03 * width

    def val(j):
        T = max(DTE - (j - i) * 1.4, 0.5) / 365
        return bs(rows[j][4], Ks, T, vols[j], kind) - bs(rows[j][4], Kl, T, vols[j], kind)

    credit = val(i) - cost / 2
    if credit <= 0.05 * width:
        return None
    for j in range(i + 1, min(i + 1 + HOLD, len(rows))):
        v = val(j) + cost / 2
        pnl = credit - v
        if pnl >= 0.5 * credit or pnl <= -credit or j == i + HOLD:
            return pnl / credit, pnl / width
    return None


def long_trade(rows, vols, i, d, stop=0.5, target=1.0, hold=20, dte=45):
    """Buy a slightly in-the-money call or put (about 0.6 delta), 45 days out."""
    S, sig = rows[i][4], vols[i]
    T0 = dte / 365
    kind = "C" if d > 0 else "P"
    K = S * math.exp((-0.25 if d > 0 else 0.25) * sig * math.sqrt(T0))

    def val(j):
        T = max(dte - (j - i) * 1.4, 0.5) / 365
        return bs(rows[j][4], K, T, vols[j], kind)

    prem = val(i) * 1.015          # about 1.5% of the premium each way for the bid/ask
    for j in range(i + 1, min(i + 1 + hold, len(rows))):
        v = val(j) * 0.985
        pnl = v - prem
        if pnl <= -stop * prem or pnl >= target * prem or j == i + hold:
            return pnl / prem, pnl
    return None


LONG_VARIANTS = {"long_opt_50_100": (0.5, 1.0, 20), "long_opt_35_70": (0.35, 0.7, 15),
                 "long_opt_hold10": (0.6, 3.0, 10)}


def run(bundle, sym, use_ta=True, since="2005-01-01"):
    rows = [r for r in bundle["daily"][sym] if r[0] >= since]
    vix = {r[0]: r[4] for r in bundle["daily"].get("VIX", [])} if sym == "SPY" else None
    vols = vol_series(rows, vix)
    sigs = signals(rows, use_ta)
    closes = [r[4] for r in rows]
    res = {}
    for i, sig in sigs.items():
        for name, d in sig.items():
            r = res.setdefault(name, {"dir": d, "fwd": {5: [], 10: [], 20: []}, "debit": [], "credit": [],
                                      **{k: [] for k in LONG_VARIANTS}})
            for h in (5, 10, 20):
                if i + h < len(rows):
                    r["fwd"][h].append((d or 1) * (closes[i + h] / closes[i] - 1))
            if d:
                dt_ = debit_trade(rows, vols, i, d)
                if dt_:
                    r["debit"].append({"day": rows[i][0], "r": dt_[0], "usd": 100 * dt_[1]})
                ct = credit_trade(rows, vols, i, d)
                if ct:
                    r["credit"].append({"day": rows[i][0], "r": ct[0], "usd": 100 * ct[1]})
                for k, (st, tg, hd) in LONG_VARIANTS.items():
                    lt = long_trade(rows, vols, i, d, st, tg, hd)
                    if lt:
                        r[k].append({"day": rows[i][0], "r": lt[0], "usd": 100 * lt[1]})
    out = {}
    for name, r in res.items():
        f = {}
        for h, xs in r["fwd"].items():
            if xs:
                f[h] = {"n": len(xs), "hit": round(100 * sum(1 for x in xs if x > 0) / len(xs), 1),
                        "avg_pct": round(100 * sum(xs) / len(xs), 2)}
        out[name] = {"dir": r["dir"], "fwd": f, "debit": score(r["debit"]), "credit": score(r["credit"]),
                     **{k: score(r[k]) for k in LONG_VARIANTS}}
    return out
