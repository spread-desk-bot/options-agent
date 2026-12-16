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
ZDTE_WINDOW = ((10, 0), (13, 30))
ZDTE_MAX_DEBIT_TO_WIDTH = 0.60
ZDTE_WIDTH = 1.0


def build_zerodte(ticker: str, price: float, bars_5m: list[dict], daily_bias: str | None, chain: list,
                  expiration: str, cap: float, now) -> tuple[dict | None, str]:
    """Same-day debit vertical after a break of the 30-minute opening range in the direction of
    VWAP and the daily trend."""
    from .momentum import opening_range
    if not (ZDTE_WINDOW[0] <= (now.hour, now.minute) <= ZDTE_WINDOW[1]):
        return None, "Outside the 10:00 AM to 1:30 PM window"
    if expiration != now.date().isoformat():
        return None, "No contract expiring today"
    hi, lo, vwap, done = opening_range(bars_5m)
    if not done or hi is None or vwap is None:
        return None, "Opening range still forming"
    if price > hi and price > vwap and daily_bias != "bearish":
        bull = True
    elif price < lo and price < vwap and daily_bias != "bullish":
        bull = False
    else:
        return None, f"Inside the {lo:.2f} to {hi:.2f} opening range or against VWAP/trend"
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
        lv = levels(structure, mid, qty=qty, width=ZDTE_WIDTH, sleeve="zerodte")
        t = {"sleeve": "zerodte", "ticker": ticker, "sector": "index", "direction": "bullish" if bull else "bearish",
             "structure": structure, "expiration": expiration, "dte": 0, "kind": "debit", "earnings": "none",
             "legs": {"long": lg.strike, "short": sh.strike}, "order_legs": [_leg(lg, "long"), _leg(sh, "short")],
             "width": ZDTE_WIDTH, "price": mid, "natural": natural, "qty": qty, **lv,
             "pop": round(abs(lg.delta) - (mid / ZDTE_WIDTH) * (abs(lg.delta) - abs(sh.delta)), 2)
             if lg.delta is not None and sh.delta is not None else None,
             "liquidity_ok": True, "liquidity": legs_summary([lg, sh]),
             "technicals": f"Broke the 30-min range {'high' if bull else 'low'} {hi if bull else lo:.2f}, "
                           f"{'above' if bull else 'below'} VWAP {vwap:.2f}, daily trend {daily_bias or 'mixed'}",
             "ta_score": None,
             "reason": (f"{ticker} {price:.2f} broke its opening range {'high' if bull else 'low'} "
                        f"{hi if bull else lo:.2f} and is {'above' if bull else 'below'} VWAP. Buy the {lg.strike:g} "
                        f"{kind}, sell the {sh.strike:g}, expiring today. +50% / -50% of the debit, out by 3:30 PM.")}
        return t, "ok"
    return None, last
