"""Debit spreads, butterflies and single calls or puts.

Each builder takes a scanner candidate (price, trend, levels, IV rank, expected move,
volume, earnings and the 30 to 45 day chain) and returns (ticket, reason). A ticket is
only built when the setup, the volume and the bid/ask all pass.
"""
from __future__ import annotations

import math

from .config import LIQ
from .levels import levels
from .liquidity import leg_check, legs_summary
from . import ta as TA

MAX_IV_RANK_TO_BUY = 50.0      # buying premium only when it isn't expensive
MIN_IV_RANK_FLY = 30.0
DEBIT_LONG_DELTA = (0.40, 0.65)
LONG_OPTION_DELTA = (0.30, 0.45)
MAX_DEBIT_TO_WIDTH = 0.50       # reward at least equal to risk on debit spreads
MAX_FLY_DEBIT_TO_WING = 0.30
MAX_LONG_OPTION_PRICE = 1.00


def _common(c, sleeve, structure, direction) -> dict:
    return {"sleeve": sleeve, "ticker": c.ticker, "sector": c.sector, "direction": direction,
            "structure": structure, "expiration": c.expiration, "dte": c.dte, "kind": "debit",
            "iv_rank": c.iv_rank, "iv_rank_source": c.iv_rank_source, "em_pct": c.em_pct,
            "earnings": c.earnings, "rel_volume": c.rel_volume, "liquidity_ok": True,
            "technicals": TA.summary(c.ta, direction) if c.ta else "",
            "ta_score": TA.score_for(c.ta, direction) if c.ta else None}


def _leg(o, side, ratio=1) -> dict:
    return {"occ": o.symbol, "type": o.option_type, "strike": o.strike, "side": side, "ratio": ratio}


def _directional_ok(c) -> tuple[bool, str]:
    if c.bias not in ("bullish", "bearish"):
        return False, "No clear trend"
    if c.ta:
        got = TA.score_for(c.ta, c.bias)
        if got < TA.BUY_PREMIUM_MIN:
            return False, f"Technicals {got} pts, buying premium needs {TA.BUY_PREMIUM_MIN}"
    if c.iv_rank is None:
        return False, "IV rank unknown"
    if c.iv_rank >= MAX_IV_RANK_TO_BUY:
        return False, f"IV rank {c.iv_rank:.0f} too high to buy premium"
    if c.rel_volume is None or c.rel_volume < LIQ.min_rel_volume_directional:
        rv = "n/a" if c.rel_volume is None else f"{c.rel_volume:.1f}x"
        return False, f"Volume {rv} of normal, needs {LIQ.min_rel_volume_directional:g}x to move"
    return True, ""


def _vol_note(c) -> str:
    return f"stock volume {c.rel_volume:.1f}x normal" if c.rel_volume else ""


# ---------------- debit verticals ----------------
def build_debit(c, cap: float) -> tuple[dict | None, str]:
    if not c.chain or not c.expected_move:
        return None, "No option chain"
    ok, why = _directional_ok(c)
    if not ok:
        return None, why
    bull = c.bias == "bullish"
    kind = "call" if bull else "put"
    opts = sorted([o for o in c.chain if o.option_type == kind and o.delta is not None], key=lambda o: o.strike)
    longs = [o for o in opts if DEBIT_LONG_DELTA[0] <= abs(o.delta) <= DEBIT_LONG_DELTA[1]]
    if not longs:
        return None, "No long strike between 0.40 and 0.65 delta"
    level = c.resistance if bull else c.support
    em = c.expected_move
    if level and ((bull and c.price < level <= c.price + 1.5 * em) or (not bull and c.price - 1.5 * em <= level < c.price)):
        target = level
    else:
        target = c.price + em if bull else c.price - em
    last = "No width fits the rules"
    pick = None
    for lg in sorted(longs, key=lambda o: abs(abs(o.delta) - 0.50)):
        okl, why = leg_check(lg, True)
        if not okl:
            last = f"Liquidity: {why}"
            continue
        # Start at the target strike and step toward the long strike until the spread fits.
        if bull:
            shorts = sorted([o for o in opts if lg.strike < o.strike <= target], key=lambda o: -o.strike)
        else:
            shorts = sorted([o for o in opts if target <= o.strike < lg.strike], key=lambda o: o.strike)
        for sh in shorts:
            okl, why = leg_check(sh, False)
            if not okl:
                last = f"Liquidity: {why}"
                continue
            width = round(abs(sh.strike - lg.strike), 2)
            mid = round(lg.mid - sh.mid, 2)
            natural = round(lg.ask - sh.bid, 2)
            if mid <= 0:
                last = "Spread has no value"
                continue
            if mid > MAX_DEBIT_TO_WIDTH * width:
                last = f"Debit ${mid:.2f} is over half the ${width:g} width"
                continue
            if natural > LIQ.max_debit_natural_to_mid * mid:
                last = "Bid/ask too wide for a fair fill"
                continue
            qty = math.floor(cap / (natural * 100)) if natural > 0 else 0
            if qty < 1:
                last = f"Narrowest spread costs ${natural * 100:.0f}, over the ${cap:.0f} cap"
                continue
            pick = (lg, sh, width, mid, natural, qty)
            break
        if pick:
            break
    if not pick:
        return None, last
    lg, sh, width, mid, natural, qty = pick
    lv = levels("bull_call" if bull else "bear_put", mid, qty=qty, width=width)
    pop = abs(lg.delta) - (mid / width) * (abs(lg.delta) - abs(sh.delta))
    structure = "bull_call" if bull else "bear_put"
    t = _common(c, "debit", structure, c.bias)
    t.update({
        "legs": {"long": lg.strike, "short": sh.strike}, "order_legs": [_leg(lg, "long"), _leg(sh, "short")],
        "width": width, "price": mid, "natural": natural, "qty": qty, **lv, "pop": round(pop, 2),
        "greeks": {"delta": round((lg.delta - sh.delta) * qty, 3),
                   "theta": round(((lg.theta or 0) - (sh.theta or 0)) * 100 * qty, 2),
                   "vega": round(((lg.vega or 0) - (sh.vega or 0)) * 100 * qty, 2)},
        "liquidity": legs_summary([lg, sh]) + (f"; {_vol_note(c)}" if c.rel_volume else ""),
        "reason": (f"{'Uptrend' if bull else 'Downtrend'} on {c.rel_volume:.1f}x volume with IV rank "
                   f"{c.iv_rank:.0f}. Buy the {lg.strike:g} {kind}, sell the {sh.strike:g} toward "
                   f"{'resistance' if bull else 'support'} {target:.2f}. Pays up to {(width - mid) / mid:.1f}x the risk."),
    })
    return t, "ok"


# ---------------- butterflies ----------------
def build_butterfly(c, cap: float) -> tuple[dict | None, str]:
    if not c.chain or not c.expected_move:
        return None, "No option chain"
    if c.bias != "neutral":
        return None, "Butterflies need a sideways market"
    if c.iv_rank is None or c.iv_rank < MIN_IV_RANK_FLY:
        return None, "IV too low for a butterfly"
    calls = {round(o.strike, 2): o for o in c.chain if o.option_type == "call" and o.delta is not None}
    if not calls:
        return None, "No calls in the chain"
    center = min(calls, key=lambda k: abs(k - c.price))
    goal = 0.75 * c.expected_move
    wings = sorted({round(abs(k - center), 2) for k in calls if k != center}, key=lambda w: abs(w - goal))
    last = "No butterfly fits the rules"
    for w in wings:
        lo, up = calls.get(round(center - w, 2)), calls.get(round(center + w, 2))
        if not lo or not up:
            continue
        mid_c = calls[center]
        bad = ""
        for o, key in ((mid_c, True), (lo, False), (up, False)):
            okl, why = leg_check(o, key)
            if not okl:
                bad = why
                break
        if bad:
            last = f"Liquidity: {bad}"
            continue
        debit = round(lo.mid - 2 * mid_c.mid + up.mid, 2)
        natural = round(lo.ask - 2 * mid_c.bid + up.ask, 2)
        if debit <= 0:
            last = "Butterfly priced at zero"
            continue
        if debit > MAX_FLY_DEBIT_TO_WING * w:
            last = f"Debit ${debit:.2f} too high for a ${w:g} wing"
            continue
        if natural > 1.5 * debit:
            last = "Bid/ask too wide for a fair fill"
            continue
        qty = math.floor(cap / (natural * 100)) if natural > 0 else 0
        if qty < 1:
            last = f"One butterfly costs ${natural * 100:.0f}, over the ${cap:.0f} cap"
            continue
        lv = levels("butterfly", debit, qty=qty, width=w)

        def delta_at(x):  # straight-line call delta between listed strikes
            ks = sorted(calls)
            for a, b in zip(ks, ks[1:]):
                if a <= x <= b:
                    da, db = calls[a].delta, calls[b].delta
                    return da + (db - da) * (x - a) / (b - a)
            return calls[ks[0]].delta if x < ks[0] else calls[ks[-1]].delta

        pop = max(0.0, delta_at(lo.strike + debit) - delta_at(up.strike - debit))
        t = _common(c, "debit", "butterfly", "neutral")
        t.update({
            "legs": {"lower": lo.strike, "center": center, "upper": up.strike},
            "order_legs": [_leg(lo, "long"), _leg(mid_c, "short", 2), _leg(up, "long")],
            "width": w, "price": debit, "natural": natural, "qty": qty, **lv, "pop": round(pop, 2),
            "greeks": {"delta": round((lo.delta - 2 * mid_c.delta + up.delta) * qty, 3),
                       "theta": round(((lo.theta or 0) - 2 * (mid_c.theta or 0) + (up.theta or 0)) * 100 * qty, 2),
                       "vega": round(((lo.vega or 0) - 2 * (mid_c.vega or 0) + (up.vega or 0)) * 100 * qty, 2)},
            "liquidity": legs_summary([lo, mid_c, up]),
            "reason": (f"Sideways with IV rank {c.iv_rank:.0f}. Call butterfly centered at {center:g}, the "
                       f"current price, with ${w:g} wings. Risks ${debit * 100:.0f} to make up to ${(w - debit) * 100:.0f} each."),
        })
        return t, "ok"
    return None, last


# ---------------- single calls and puts ----------------
def build_long_option(c, cap: float) -> tuple[dict | None, str]:
    if not c.chain:
        return None, "No option chain"
    ok, why = _directional_ok(c)
    if not ok:
        return None, why
    bull = c.bias == "bullish"
    kind = "call" if bull else "put"
    max_price = min(MAX_LONG_OPTION_PRICE, cap / 100)
    cands = [o for o in c.chain if o.option_type == kind and o.delta is not None
             and LONG_OPTION_DELTA[0] <= abs(o.delta) <= LONG_OPTION_DELTA[1]]
    if not cands:
        return None, "No strike between 0.30 and 0.45 delta"
    priced = [o for o in cands if o.ask <= max_price]
    if not priced:
        return None, f"Cheapest qualifying option is ${min(o.ask for o in cands):.2f}, over the ${max_price:.2f} limit"
    last = "Liquidity failed on every strike"
    for o in sorted(priced, key=lambda o: abs(abs(o.delta) - 0.35)):
        okl, why = leg_check(o, True)
        if not okl:
            last = f"Liquidity: {why}"
            continue
        qty = math.floor(cap / (o.ask * 100))
        if qty < 1:
            continue
        lv = levels("long_" + kind, o.mid, qty=qty)
        t = _common(c, "options", "long_" + kind, c.bias)
        t.update({
            "legs": {"strike": o.strike}, "order_legs": [_leg(o, "long")], "width": 0,
            "price": o.mid, "natural": o.ask, "qty": qty, **lv, "pop": None,
            "greeks": {"delta": round(o.delta * qty, 3), "theta": round((o.theta or 0) * 100 * qty, 2),
                       "vega": round((o.vega or 0) * 100 * qty, 2)},
            "liquidity": legs_summary([o]) + (f"; {_vol_note(c)}" if c.rel_volume else ""),
            "reason": (f"{'Uptrend' if bull else 'Downtrend'} on {c.rel_volume:.1f}x volume with IV rank "
                       f"{c.iv_rank:.0f}. Buy the {o.strike:g} {kind} at {abs(o.delta):.2f} delta for about "
                       f"${o.mid:.2f}. Stop at half the premium, target a double."),
        })
        return t, "ok"
    return None, last


# ---------------- 0DTE debit spreads (SPY / QQQ) ----------------
ZDTE_TICKERS = ("SPY", "QQQ")
# Backtest: SPY's edge held with entries until 3:00 PM (18 trades, +0.42R vs 14, +0.38R to 11:30);
# QQQ's faded after 11:30, so it keeps the morning window.
ZDTE_WINDOWS = {"SPY": ((10, 0), (15, 0)), "QQQ": ((10, 0), (11, 30))}
ZDTE_WINDOW = ((10, 0), (15, 0))       # the widest of them, for the scan loop


def zdte_window(ticker: str):
    from . import session
    start, end = ZDTE_WINDOWS.get(ticker, ((10, 0), (11, 30)))
    return start, min(end, session.at(15, 0))     # never within an hour of the close


def window_text(ticker: str) -> str:
    (h1, m1), (h2, m2) = zdte_window(ticker)
    f = lambda h, m: f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"
    return f"{f(h1, m1)} to {f(h2, m2)}"
ZDTE_MAX_DEBIT_TO_WIDTH = 0.60
ZDTE_WIDTH = 1.0


def _ema(xs: list[float], n: int) -> list[float]:
    if not xs:
        return []
    k = 2 / (n + 1)
    out = [xs[0]]
    for x in xs[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def daily_numbers(daily: list[dict], today: str) -> tuple[float | None, float | None]:
    """(yesterday's close, its 20-day average), prior days only."""
    closes = [float(b["close"]) for b in daily if str(b.get("date", ""))[:10] < today]
    if len(closes) < 20:
        return None, None
    return closes[-1], sum(closes[-20:]) / 20


def daily_trend(daily: list[dict], today: str) -> bool | None:
    """True if yesterday's close was above its 20-day average, False if below (prior days only)."""
    c, a = daily_numbers(daily, today)
    return None if c is None else c > a


def m15_trend(bars_15m: list[dict], now) -> bool | None:
    """True if the last finished 15-minute close is above the 15-minute 20 EMA, False if below."""
    c, e = m15_numbers(bars_15m, now)
    return None if c is None else c > e


def m15_numbers(bars_15m: list[dict], now) -> tuple[float | None, float | None]:
    """(last finished 15-minute close, 15-minute 20 EMA). Bars carry their start time; only bars
    finished by now count."""
    stamp = now.strftime("%Y-%m-%dT%H:%M")
    done = []
    for b in bars_15m:
        t = str(b["time"])[:16].replace(" ", "T")
        h, m = int(t[11:13]), int(t[14:16]) + 15
        end = f"{t[:11]}{h + m // 60:02d}:{m % 60:02d}"
        if end <= stamp:
            done.append(float(b["close"]))
    if len(done) < 20:
        return None, None
    e = _ema(done, 20)
    return done[-1], e[-1]


def build_zerodte(ticker: str, price: float, bars_5m: list[dict], daily_up: bool | None, m15_up: bool | None,
                  chain: list, expiration: str, cap: float, now, ctx: dict | None = None,
                  bar_minutes: int = 5) -> tuple[dict | None, str]:
    """SPY/QQQ opening range breakout, only with the trend agreeing on three timeframes:
    the 5-minute price outside the 30-minute opening range and on that side of VWAP, the
    15-minute close on that side of its 20 EMA, and the daily close on that side of its 20-day
    average. Buys a same-day $1-wide debit spread. Stop -50%, no profit cap, out by 3:30 PM."""
    from .momentum import opening_range
    w = zdte_window(ticker)
    if not (w[0] <= (now.hour, now.minute) <= w[1]):
        return None, f"{ticker} trades only {window_text(ticker)}"
    if expiration != now.date().isoformat():
        return None, "No contract expiring today"
    # Only finished 5-minute bars count: the signal is a bar that CLOSED past the range. Triggering
    # on the live price mid-bar (what the bot did until Dec 23) bought wicks that snapped back;
    # in the backtest it cut the edge by about a quarter on both SPY and QQQ.
    stamp = now.strftime("%Y-%m-%dT%H:%M")

    def ended(b):
        t = str(b["time"])[:16].replace(" ", "T")
        m = int(t[11:13]) * 60 + int(t[14:16]) + bar_minutes
        return f"{t[:11]}{m // 60:02d}:{m % 60:02d}" <= stamp
    closed = [b for b in bars_5m if ended(b)]
    hi, lo, vwap, done = opening_range(closed)
    if not done or hi is None or vwap is None or not closed:
        return None, "Opening range still forming"
    if daily_up is None or m15_up is None:
        return None, "Not enough daily or 15-minute history for the trend check"
    lastc = float(closed[-1]["close"])
    bar = str(closed[-1]["time"])[11:16]
    if lastc > hi and lastc > vwap:
        bull = True
    elif lastc < lo and lastc < vwap:
        bull = False
    else:
        return None, (f"No {bar_minutes}-minute close past the {lo:.2f} to {hi:.2f} opening range on the VWAP side "
                      f"(last close {lastc:.2f}, {bar} bar)")
    if (bull and price <= hi) or (not bull and price >= lo):
        return None, f"The {bar} bar closed past the range but the price is back inside ({price:.2f})"
    if daily_up != bull:
        return None, f"Broke {'up' if bull else 'down'} but the daily trend is {'up' if daily_up else 'down'}"
    if m15_up != bull:
        return None, f"Broke {'up' if bull else 'down'} but the 15-minute trend is {'up' if m15_up else 'down'}"
    kind = "call" if bull else "put"
    opts = {round(o.strike, 2): o for o in chain if o.option_type == kind}
    strikes = sorted(opts)
    if not strikes:
        return None, "No chain"
    # Long leg at the money, stepping out of the money until the debit fits the cap.
    atm = min(strikes, key=lambda k: abs(k - price))
    order = [k for k in strikes if (k >= atm if bull else k <= atm)]
    order = order if bull else list(reversed(order))
    last = "No strike fits the cap"
    for k in order[:6]:
        lg, sh = opts.get(k), opts.get(round(k + ZDTE_WIDTH if bull else k - ZDTE_WIDTH, 2))
        if not lg or not sh:
            continue
        ok, why = leg_check(lg, True)
        ok2, why2 = leg_check(sh, False)
        if not (ok and ok2):
            last = f"Liquidity: {why or why2}"
            continue
        mid = round(lg.mid - sh.mid, 2)
        natural = round(lg.ask - sh.bid, 2)
        if mid <= 0:
            continue
        if mid > ZDTE_MAX_DEBIT_TO_WIDTH * ZDTE_WIDTH:
            last = f"Debit ${mid:.2f} over 60% of the width"
            continue
        if natural > LIQ.max_debit_natural_to_mid * mid:
            last = "Bid/ask too wide"
            continue
        qty = math.floor(cap / (natural * 100)) if natural > 0 else 0
        if qty < 1:
            last = f"Spread costs ${natural * 100:.0f}, over the ${cap:.0f} cap"
            continue
        structure = "bull_call" if bull else "bear_put"
        lv = levels(structure, mid, qty=qty, width=ZDTE_WIDTH, sleeve="zerodte", ticker=ticker)
        trend = "up" if bull else "down"
        ctx = ctx or {}
        f2 = lambda x: "n/a" if x is None else f"{x:.2f}"
        signal = [
            {"check": f"A {bar_minutes}-minute bar closed past the opening range", "ok": True,
             "saw": f"{bar} bar closed {lastc:.2f} vs range {lo:.2f} to {hi:.2f} (9:30 to 10:00); now {price:.2f}"},
            {"check": f"On the {'upper' if bull else 'lower'} side of VWAP", "ok": True, "saw": f"VWAP {vwap:.2f}"},
            {"check": f"15-minute trend {trend}", "ok": True,
             "saw": f"close {f2(ctx.get('m15_close'))} vs 20 EMA {f2(ctx.get('m15_ema'))}"},
            {"check": f"Daily trend {trend}", "ok": True,
             "saw": f"yesterday {f2(ctx.get('daily_close'))} vs 20-day average {f2(ctx.get('daily_avg'))}"},
            {"check": f"Entry window {window_text(ticker)}", "ok": True, "saw": now.strftime("%I:%M %p").lstrip("0")},
            {"check": "Debit at most 60% of the $1 width", "ok": True, "saw": f"${mid:.2f} mid, ${natural:.2f} at the ask"},
            {"check": "Both legs liquid", "ok": True, "saw": legs_summary([lg, sh])},
        ]
        t = {"sleeve": "zerodte", "ticker": ticker, "sector": "index", "direction": "bullish" if bull else "bearish",
             "structure": structure, "expiration": expiration, "dte": 0, "kind": "debit", "earnings": "none",
             "legs": {"long": lg.strike, "short": sh.strike}, "order_legs": [_leg(lg, "long"), _leg(sh, "short")],
             "width": ZDTE_WIDTH, "price": mid, "natural": natural, "qty": qty, **lv,
             "pop": round(abs(lg.delta) - (mid / ZDTE_WIDTH) * (abs(lg.delta) - abs(sh.delta)), 2)
             if lg.delta is not None and sh.delta is not None else None,
             "liquidity_ok": True, "liquidity": legs_summary([lg, sh]),
             "technicals": (f"5-min broke the opening range {'high' if bull else 'low'} {hi if bull else lo:.2f}, "
                            f"{'above' if bull else 'below'} VWAP {vwap:.2f}; 15-min trend {trend}; daily trend {trend}"),
             "ta_score": None, "signal": signal,
             "reason": (f"{ticker} {price:.2f} broke its opening range {'high' if bull else 'low'} "
                        f"{hi if bull else lo:.2f} with the 5-minute, 15-minute and daily trends all {trend}. "
                        f"Buy the {lg.strike:g} {kind}, sell the {sh.strike:g}, expiring today. Stop at "
                        f"-{int(round(100 * -lv['stop_at'] / lv['max_loss']))}% of "
                        f"the debit, no profit cap, out by 3:30 PM.")}
        return t, "ok"
    return None, last


# ---------- Swing call spreads on SPY / QQQ ----------
SWING_TICKERS = ("SPY", "QQQ")
SWING_DTE = (35, 60)            # aim for about 45 days out
SWING_OFFSET = 0.0              # long strike just under the price, short $2 to $3 above it (backtested as -0%/+0.4%)
SWING_WIDTH = (2.0, 6.0)
SWING_HOLD_DAYS = 28            # calendar days, about 20 trading days
SWING_WINDOW = ((15, 30), (15, 50))


def _rsi(closes: list[float], n: int) -> float | None:
    if len(closes) < n + 1:
        return None
    g = l = 0.0
    for a, b in zip(closes[-n - 1:-1], closes[-n:]):
        g += max(b - a, 0)
        l += max(a - b, 0)
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def swing_numbers(closes: list[float]) -> dict:
    if len(closes) < 201:
        return {}
    return {"price": round(closes[-1], 2), "sma50": round(sum(closes[-50:]) / 50, 2),
            "sma200": round(sum(closes[-200:]) / 200, 2), "rsi2": round(_rsi(closes, 2) or 0, 1),
            "high20": round(max(closes[-20:]), 2)}


def swing_signal(closes: list[float]) -> tuple[str | None, str]:
    """closes end with today's price. Returns (signal name or None, explanation)."""
    if len(closes) < 201:
        return None, "Not enough history"
    c = closes[-1]
    s50, s200 = sum(closes[-50:]) / 50, sum(closes[-200:]) / 200
    if c <= s200:
        return None, f"Below its 200-day average ({s200:.2f}), no bullish swing"
    r2 = _rsi(closes, 2)
    if r2 is not None and r2 < 10:
        return "dip", f"2-day RSI {r2:.0f} (a sharp dip) above the 200-day average"
    if c >= max(closes[-20:]) and c > s50 > s200:
        return "breakout", "New 20-day high in an uptrend (above the 50- and 200-day averages)"
    return None, f"Uptrend, but no dip (2-day RSI {r2:.0f}) or 20-day high today"


def build_swing(ticker: str, price: float, closes: list[float], chain: list, expiration: str, dte: int,
                cap: float, today) -> tuple[dict | None, str]:
    import datetime as _dt
    sig, why = swing_signal(closes)
    if not sig:
        return None, why
    calls = {round(o.strike, 2): o for o in chain if o.option_type == "call"}
    strikes = sorted(calls)
    lows = [k for k in strikes if k <= price * (1 - SWING_OFFSET)]
    if not lows:
        return None, "No strikes around the price"
    k1 = lows[-1]
    pick, last = None, f"No ${SWING_WIDTH[0]:g} to ${SWING_WIDTH[1]:g} wide spread around {price:.2f}"
    # Narrowest spread whose short strike is above the price (about $2 to $3 on SPY/QQQ) that passes.
    for k2 in [k for k in strikes if k > price and SWING_WIDTH[0] <= k - k1 <= SWING_WIDTH[1]]:
        lg, sh = calls[k1], calls[k2]
        ok, w1 = leg_check(lg, True)
        ok2, w2 = leg_check(sh, False)
        mid, natural, width = round(lg.mid - sh.mid, 2), round(lg.ask - sh.bid, 2), k2 - k1
        if not (ok and ok2):
            last = f"Liquidity: {w1 or w2}"
        elif mid <= 0 or mid >= 0.8 * width:
            last = f"Debit ${mid:.2f} doesn't fit a ${width:g} spread"
        elif natural > LIQ.max_debit_natural_to_mid * mid:
            last = "Bid/ask too wide"
        elif natural * 100 > cap:
            last = f"Spread costs ${natural * 100:.0f}, over the ${cap:.0f} cap"
            break     # wider ones only cost more
        else:
            pick = (lg, sh, mid, natural, width)
            break
    if not pick:
        return None, last
    lg, sh, mid, natural, width = pick
    k2 = sh.strike
    qty = max(1, math.floor(cap / (natural * 100)))
    lv = levels("bull_call", mid, qty=qty, width=width, sleeve="swing")
    n = swing_numbers(closes)
    signal = [
        {"check": "Above the 200-day average", "ok": True, "saw": f"{n['price']} vs {n['sma200']}"},
        {"check": "Sharp dip (2-day RSI under 10)" if sig == "dip" else "New 20-day high, above the 50-day",
         "ok": True, "saw": (f"2-day RSI {n['rsi2']}" if sig == "dip"
                             else f"{n['price']} vs 20-day high {n['high20']}, 50-day {n['sma50']}")},
        {"check": "About 45 days out", "ok": True, "saw": f"{expiration} ({dte} days)"},
        {"check": "Spread fits the $150 budget", "ok": True,
         "saw": f"{qty} x ${natural * 100:.0f} at the ask (cap ${cap:.0f})"},
        {"check": "Both legs liquid", "ok": True, "saw": legs_summary([lg, sh])},
    ]
    hold_until = (today + _dt.timedelta(days=SWING_HOLD_DAYS)).isoformat()
    return {"sleeve": "swing", "ticker": ticker, "sector": "index", "direction": "bullish", "structure": "bull_call",
            "expiration": expiration, "dte": dte, "kind": "debit", "earnings": "none", "hold_until": hold_until,
            "legs": {"long": k1, "short": k2}, "order_legs": [_leg(lg, "long"), _leg(sh, "short")],
            "width": width, "price": mid, "natural": natural, "qty": qty, **lv,
            "pop": None, "liquidity_ok": True, "liquidity": legs_summary([lg, sh]),
            "technicals": why, "ta_score": None, "signal": signal,
            "reason": (f"{ticker} {price:.2f}: {why}. Buy the {k1:g} call, sell the {k2:g}, {expiration} "
                       f"({dte} days). Stop -50% of the debit, target +100%, out by {hold_until}.")}, "ok"


# ---------- Bear call spreads on QQQ / IWM: the bearish swing side ----------
BEAR_TICKERS = ("QQQ", "IWM")
BEAR_DTE = (21, 45)              # aim for about 30 days out
BEAR_WIDTH = 1.0
BEAR_SHORT_DELTA = 0.25
BEAR_MIN_CREDIT = 0.15
BEAR_HOLD_DAYS = 21              # calendar days, about 15 trading days
BEAR_EXIT_DTE = 7
BEAR_WINDOW = ((15, 30), (15, 50))


def bear_signal(closes: list[float]) -> tuple[str | None, str]:
    """Overbought inside a downtrend: below the 200-day average with a 2-day RSI over 90."""
    if len(closes) < 201:
        return None, "Not enough history"
    c = closes[-1]
    s200 = sum(closes[-200:]) / 200
    r2 = _rsi(closes, 2) or 0
    if c >= s200:
        return None, f"Above its 200-day average ({s200:.2f}), no bearish setup"
    if r2 <= 90:
        return None, f"Downtrend, but not overbought (2-day RSI {r2:.0f}, needs over 90)"
    return "overbought", f"2-day RSI {r2:.0f} (overbought) below the 200-day average {s200:.2f}"


def build_bearcall(ticker: str, price: float, closes: list[float], chain: list, expiration: str, dte: int,
                   cap: float, today) -> tuple[dict | None, str]:
    import datetime as _dt
    sig, why = bear_signal(closes)
    if not sig:
        return None, why
    calls = {round(o.strike, 2): o for o in chain if o.option_type == "call"}
    # Only strikes with a call exactly $1 above (far-out QQQ strikes can be $5 apart).
    otm = [k for k in sorted(calls) if k > price and round(k + BEAR_WIDTH, 2) in calls]
    if not otm:
        return None, "No $1-wide call spread above the price"
    with_delta = [k for k in otm if calls[k].delta is not None]
    if with_delta:
        ks = min(with_delta, key=lambda k: abs(abs(calls[k].delta) - BEAR_SHORT_DELTA))
    else:
        ks = min(otm, key=lambda k: abs(k - price * 1.04))
    kl = round(ks + BEAR_WIDTH, 2)
    if kl not in calls:
        return None, f"No {kl:g} call to buy above the {ks:g}"
    sh, lg = calls[ks], calls[kl]
    ok, w1 = leg_check(sh, False)
    ok2, w2 = leg_check(lg, True)
    if not (ok and ok2):
        return None, f"Liquidity: {w1 or w2}"
    credit = round(sh.mid - lg.mid, 2)
    natural = round(sh.bid - lg.ask, 2)
    if credit < BEAR_MIN_CREDIT:
        return None, f"Credit ${credit:.2f} is under ${BEAR_MIN_CREDIT:.2f}"
    if natural <= 0 or natural < 0.6 * credit:
        return None, "Bid/ask too wide"
    risk_each = (BEAR_WIDTH - credit) * 100
    qty = math.floor(cap / risk_each) if risk_each > 0 else 0
    if qty < 1:
        return None, f"Risk ${risk_each:.0f} a spread, over the ${cap:.0f} cap"
    lv = levels("bear_call", credit, qty=qty, width=BEAR_WIDTH, sleeve="credit")
    lv["exit_dte"] = BEAR_EXIT_DTE
    hold_until = (today + _dt.timedelta(days=BEAR_HOLD_DAYS)).isoformat()
    s200 = sum(closes[-200:]) / 200
    r2 = _rsi(closes, 2) or 0
    signal = [
        {"check": "Below the 200-day average (downtrend)", "ok": True, "saw": f"{price:.2f} vs {s200:.2f}"},
        {"check": "Overbought: 2-day RSI over 90", "ok": True, "saw": f"2-day RSI {r2:.0f}"},
        {"check": "Short call near 25 delta", "ok": True,
         "saw": f"{ks:g} call, delta {abs(sh.delta):.2f}" if sh.delta is not None else f"{ks:g} call"},
        {"check": "About 30 days out", "ok": True, "saw": f"{expiration} ({dte} days)"},
        {"check": f"Credit at least ${BEAR_MIN_CREDIT:.2f}", "ok": True, "saw": f"${credit:.2f} mid, ${natural:.2f} at the bid"},
        {"check": "Risk fits the budget", "ok": True, "saw": f"{qty} x ${risk_each:.0f} (cap ${cap:.0f})"},
        {"check": "Both legs liquid", "ok": True, "saw": legs_summary([sh, lg])},
    ]
    return {"sleeve": "credit", "ticker": ticker, "sector": "index", "direction": "bearish", "structure": "bear_call",
            "expiration": expiration, "dte": dte, "kind": "credit", "earnings": "none", "hold_until": hold_until,
            "legs": {"short_call": ks, "long_call": kl}, "order_legs": [_leg(sh, "short"), _leg(lg, "long")],
            "width": BEAR_WIDTH, "price": credit, "natural": natural, "qty": qty, **lv,
            "pop": round(1 - abs(sh.delta), 2) if sh.delta is not None else None,
            "liquidity_ok": True, "liquidity": legs_summary([sh, lg]), "technicals": why, "ta_score": None,
            "signal": signal,
            "reason": (f"{ticker} {price:.2f}: {why}. Sell the {ks:g} call, buy the {kl:g}, {expiration} ({dte} days) "
                       f"for ${credit:.2f}. Take profit at 50% of the credit, stop at a loss equal to the credit, "
                       f"out by {hold_until} or {BEAR_EXIT_DTE} days to expiration.")}, "ok"


# ---------- ORB with a single call or put (SPY only): the higher-risk kicker ----------
ORB_LONG_TICKERS = ("SPY",)
ORB_LONG_MAX_STEPS = 4           # at most 4 strikes out of the money
ORB_LONG_MIN_PRICE = 0.30
ORB_LONG_MAX_QTY = 4


def build_orb_long(spread: dict, price: float, chain: list, cap: float) -> tuple[dict | None, str]:
    """Same signal as the ORB spread (already checked); buys one same-day call or put instead.
    Backtest (SPY, Oct to Dec 2026, model prices): capped near $150, +0.96R a trade but only 39%
    winners, most of the profit from 2 or 3 big trend days. Stop -50% of the premium, no profit
    cap, out by 3:30 PM."""
    bull = spread["direction"] == "bullish"
    kind = "call" if bull else "put"
    opts = {round(o.strike, 2): o for o in chain if o.option_type == kind}
    strikes = sorted(opts)
    if not strikes:
        return None, "No chain"
    atm = min(strikes, key=lambda k: abs(k - price))
    order = [k for k in strikes if (k >= atm if bull else k <= atm)]
    order = order if bull else list(reversed(order))
    last = f"No {kind} within {ORB_LONG_MAX_STEPS} strikes of the money fits the ${cap:.0f} budget"
    for k in order[:ORB_LONG_MAX_STEPS + 1]:
        o = opts[k]
        okl, why = leg_check(o, True)
        if not okl:
            last = f"Liquidity: {why}"
            continue
        if o.ask * 100 > cap:
            continue
        if o.mid < ORB_LONG_MIN_PRICE:
            last = f"Only options under ${ORB_LONG_MIN_PRICE:.2f} fit, too far out of the money"
            break
        qty = max(1, min(ORB_LONG_MAX_QTY, int(cap // (o.ask * 100))))   # 2+ so half can come off at +50%
        lv = levels("long_" + kind, o.mid, qty=qty, sleeve="orblong")
        signal = [dict(s) for s in (spread.get("signal") or []) if "Debit" not in s["check"] and "legs" not in s["check"]]
        signal += [{"check": f"Within {ORB_LONG_MAX_STEPS} strikes of the money and fits the budget", "ok": True,
                    "saw": f"{k:g} {kind} at ${o.ask:.2f} (cap ${cap:.0f}), delta {abs(o.delta):.2f}"
                    if o.delta is not None else f"{k:g} {kind} at ${o.ask:.2f}"},
                   {"check": "Liquid", "ok": True, "saw": legs_summary([o])}]
        return {"sleeve": "orblong", "ticker": spread["ticker"], "sector": "index", "direction": spread["direction"],
                "structure": "long_" + kind, "expiration": spread["expiration"], "dte": 0, "kind": "debit",
                "earnings": "none", "legs": {"strike": k}, "order_legs": [_leg(o, "long")], "width": 0,
                "price": o.mid, "natural": o.ask, "qty": qty, **lv, "pop": None, "liquidity_ok": True,
                "liquidity": legs_summary([o]), "technicals": spread.get("technicals"), "ta_score": None,
                "signal": signal,
                "reason": (f"Same opening range breakout signal as the spread: {spread.get('technicals')}. "
                           f"Buy {qty} {k:g} {kind}{'s' if qty > 1 else ''} expiring today for about ${o.mid:.2f}. "
                           f"Stop at half the premium; at +50% sell half (or the single contract) and move the "
                           f"stop to breakeven; out by 3:30 PM.")}, "ok"
    return None, last


# ---------- 3x ETF shares on the SPY/QQQ ORB signal ----------
LEV_ETFS = {"SPY": ("UPRO", "SPXU"), "QQQ": ("TQQQ", "SQQQ")}   # (up, down)
LEV_STOP = 0.03            # 3% under the entry on the 3x ETF (about 1% on SPY/QQQ)
LEV_CAP = 0.50             # sell everything at +50% (in practice the 3:30 exit comes first)
LEV_POSITION_PCT = 0.50    # position value up to half the account


def build_lev3x(spread: dict, quote: dict, equity: float, room: float, today) -> tuple[dict | None, str]:
    """Same ORB signal as the spread; buys shares of the 3x ETF instead (the inverse one on a
    downside break, so it's always a plain share purchase). Backtest (Oct to Dec 2026): SPY signal
    on UPRO/SPXU 18 trades, 67% won, +1.9% a trade; QQQ on TQQQ/SQQQ 13 trades, 77% won, +2.0%.
    Stop 3% under the entry, out by 3:30 PM."""
    import datetime as _dt
    sig = spread["ticker"]
    bull = spread["direction"] == "bullish"
    etf = LEV_ETFS[sig][0 if bull else 1]
    try:
        ask, bid, last = float(quote.get("ask") or 0), float(quote.get("bid") or 0), float(quote.get("last") or 0)
    except (TypeError, ValueError):
        return None, f"No quote for {etf}"
    if ask <= 0 or bid <= 0:
        return None, f"No bid/ask for {etf}"
    if (ask - bid) / ask > 0.002:
        return None, f"{etf} bid/ask too wide ({100 * (ask - bid) / ask:.2f}%)"
    value_cap = LEV_POSITION_PCT * equity
    shares = int(value_cap // ask)
    if room < shares * ask * LEV_STOP:
        shares = int(room // (ask * LEV_STOP))
    if shares < 1:
        return None, f"One {etf} share at ${ask:.2f} doesn't fit"
    stop = round(ask * (1 - LEV_STOP), 2)
    target = round(ask * (1 + LEV_CAP), 2)
    max_loss = round((ask - stop) * shares, 2)
    hold_until = (today + _dt.timedelta(days=1)).isoformat()   # the 3:30 PM exit closes it first
    signal = [dict(s) for s in (spread.get("signal") or []) if "Debit" not in s["check"] and "legs" not in s["check"]]
    signal += [{"check": f"{etf} bid/ask under 0.2%", "ok": True, "saw": f"{bid:.2f} x {ask:.2f}"},
               {"check": "Position up to half the account", "ok": True,
                "saw": f"{shares} shares x ${ask:.2f} = ${shares * ask:.0f}; 3% stop risks ${max_loss:.0f}"}]
    return {"sleeve": "lev3x", "kind": "stock", "structure": "stock", "ticker": etf, "signal_ticker": sig,
            "sector": "index", "direction": "bullish", "expiration": hold_until, "hold_until": hold_until, "dte": 0,
            "price": round(ask, 2), "shares": shares, "qty": shares, "stop_price": stop, "target_price": target,
            "max_loss": max_loss, "max_profit": round((target - ask) * shares, 2), "stop_at": -max_loss,
            "target_at": round((target - ask) * shares, 2), "exit_dte": None, "pop": None, "earnings": "none",
            "liquidity_ok": True, "liquidity": f"{etf} bid/ask {100 * (ask - bid) / ask:.2f}%",
            "technicals": spread.get("technicals"), "ta_score": None, "signal": signal,
            "reason": (f"{sig} opening range breakout {'up' if bull else 'down'} ({spread.get('technicals')}). "
                       f"Buy {shares} {etf} ({'3x ' + sig if bull else '3x inverse ' + sig}) at ${ask:.2f}. "
                       f"Stop {stop:.2f} (3%), out by 3:30 PM.")}, "ok"
