"""Subagent 2: Volatility and Greeks analyst. Turns a candidate into a spread ticket."""
from __future__ import annotations

import math

from .config import RULES
from .levels import levels, credit_stop
from .liquidity import leg_check, legs_summary
from . import ta as TA


def _by_strike(chain, kind):
    return {round(o.strike, 2): o for o in chain if o.option_type == kind}


def _side(chain, kind, price, level, em, cap):
    """Best vertical on one side. Returns (spread dict, None) or (None, reason)."""
    legs = _by_strike(chain, kind)
    if kind == "put":
        limit = price - RULES.min_em_multiple * em if em else None
        shorts = [o for o in legs.values() if o.strike < price]
    else:
        limit = price + RULES.min_em_multiple * em if em else None
        shorts = [o for o in legs.values() if o.strike > price]

    shorts = [o for o in shorts if o.delta is not None
              and RULES.short_delta_min <= abs(o.delta) <= RULES.short_delta_max]
    if not shorts:
        return None, "No short strike in the 0.20 to 0.30 delta band"

    def beyond(o):
        ok_em = limit is None or (o.strike <= limit if kind == "put" else o.strike >= limit)
        ok_lvl = level is not None and (o.strike <= level if kind == "put" else o.strike >= level)
        return ok_em and ok_lvl

    shorts = [o for o in shorts if beyond(o)]
    if not shorts:
        return None, "No short strike beyond both the HTF level and the expected-move buffer"

    best, best_score, last_reason = None, None, "No width fits the rules"
    for s in shorts:
        ok, why = leg_check(s, True)
        if not ok:
            last_reason = f"Liquidity: {why}"
            continue
        for w in RULES.allowed_widths:
            long_strike = round(s.strike - w if kind == "put" else s.strike + w, 2)
            lg = legs.get(long_strike)
            if lg is None:
                continue
            ok, why = leg_check(lg, False)
            if not ok:
                last_reason = f"Liquidity: {why}"
                continue
            mid = round(s.mid - lg.mid, 2)
            natural = round(s.bid - lg.ask, 2)
            if mid <= 0 or mid / w < RULES.min_credit_to_width:
                last_reason = f"Credit under {RULES.min_credit_to_width:.0%} of width"
                continue
            if natural <= 0 or natural / mid < RULES.min_natural_to_mid:
                last_reason = "Bid/ask too wide for a fair fill"
                continue
            loss_per = round((w - natural) * 100, 2)
            if loss_per > cap:
                last_reason = f"Max loss ${loss_per:.0f} over the ${cap:.0f} cap"
                continue
            score = mid / w
            if best_score is None or score > best_score:
                best_score = score
                best = {"short": s, "long": lg, "width": w, "mid": mid, "natural": natural,
                        "loss_per": loss_per}
    return (best, None) if best else (None, last_reason)


def _greeks(spreads, qty):
    d = th = v = 0.0
    for sp in spreads:
        s, lg = sp["short"], sp["long"]
        d += (lg.delta or 0) - (s.delta or 0)
        th += ((lg.theta or 0) - (s.theta or 0)) * 100
        v += ((lg.vega or 0) - (s.vega or 0)) * 100
    return {"delta": round(d * qty, 3), "theta": round(th * qty, 2), "vega": round(v * qty, 2)}


def build_ticket(c, cap: float) -> tuple[dict | None, str]:
    """Return (ticket, reason). ticket is None when nothing fits the rules."""
    if c.status != "ready" or not c.chain:
        return None, c.note
    if c.ta:
        need = TA.RANGE_MIN if c.structure == "iron_condor" else TA.SELL_PREMIUM_MIN
        got = TA.score_for(c.ta, c.bias)
        if got < need:
            return None, f"Technicals too weak ({got} vs {need} needed)"
    em = c.expected_move
    if c.structure == "bull_put":
        sp, why = _side(c.chain, "put", c.price, c.support, em, cap)
        if not sp:
            return None, why
        spreads = [sp]
        legs = {"short_put": sp["short"].strike, "long_put": sp["long"].strike}
        occ = {"short_put": sp["short"].symbol, "long_put": sp["long"].symbol}
        mid, natural, loss_per = sp["mid"], sp["natural"], sp["loss_per"]
        pop = 1 - abs(sp["short"].delta)
        reason = (f"Bullish trend. Short {sp['short'].strike:g} put sits under HTF support "
                  f"{c.support:.2f} and at least {RULES.min_em_multiple:g}x the {c.em_pct}% expected move away.")
    elif c.structure == "bear_call":
        sp, why = _side(c.chain, "call", c.price, c.resistance, em, cap)
        if not sp:
            return None, why
        spreads = [sp]
        legs = {"short_call": sp["short"].strike, "long_call": sp["long"].strike}
        occ = {"short_call": sp["short"].symbol, "long_call": sp["long"].symbol}
        mid, natural, loss_per = sp["mid"], sp["natural"], sp["loss_per"]
        pop = 1 - abs(sp["short"].delta)
        reason = (f"Bearish trend. Short {sp['short'].strike:g} call sits above HTF resistance "
                  f"{c.resistance:.2f} and at least {RULES.min_em_multiple:g}x the {c.em_pct}% expected move away.")
    elif c.structure == "iron_condor":
        # Each side is sized against the full cap; only one side can lose at expiration.
        ps, why_p = _side(c.chain, "put", c.price, c.support, em, cap * 10)
        cs, why_c = _side(c.chain, "call", c.price, c.resistance, em, cap * 10)
        if not ps or not cs:
            return None, why_p or why_c
        if ps["width"] != cs["width"]:
            return None, "Put and call sides need the same width"
        spreads = [ps, cs]
        legs = {"long_put": ps["long"].strike, "short_put": ps["short"].strike,
                "short_call": cs["short"].strike, "long_call": cs["long"].strike}
        occ = {"long_put": ps["long"].symbol, "short_put": ps["short"].symbol,
               "short_call": cs["short"].symbol, "long_call": cs["long"].symbol}
        mid = round(ps["mid"] + cs["mid"], 2)
        natural = round(ps["natural"] + cs["natural"], 2)
        loss_per = round((ps["width"] - natural) * 100, 2)
        if loss_per > cap:
            return None, f"Max loss ${loss_per:.0f} over the ${cap:.0f} cap"
        pop = 1 - abs(ps["short"].delta) - abs(cs["short"].delta)
        reason = (f"Range-bound with IV rank {c.iv_rank:.0f}. Shorts sit outside HTF support "
                  f"{c.support:.2f} and resistance {c.resistance:.2f}.")
    else:
        return None, "No structure for this setup"

    qty = max(1, math.floor(cap / loss_per)) if loss_per <= cap else 0
    if qty == 0:
        return None, "Position size rounds to zero"
    width = spreads[0]["width"]
    order_legs = []
    for key in ("long_put", "short_put", "short_call", "long_call"):
        if key in occ:
            order_legs.append({"occ": occ[key], "type": key.split("_")[1], "strike": legs[key],
                               "side": key.split("_")[0], "ratio": 1})
    every_leg = [x for sp in spreads for x in (sp["short"], sp["long"])]
    lv = levels(c.structure, mid, qty=qty, width=width)
    return {
        "sleeve": "credit",
        "kind": "credit",
        "price": mid,
        "natural": natural,
        "order_legs": order_legs,
        "max_profit": lv["max_profit"],
        "exit_dte": lv["exit_dte"],
        "liquidity": legs_summary(every_leg) + (f"; stock volume {c.rel_volume:.1f}x normal" if c.rel_volume else ""),
        "liquidity_ok": True,
        "rel_volume": c.rel_volume,
        "technicals": TA.summary(c.ta, c.bias) if c.ta else "",
        "ta_score": TA.score_for(c.ta, c.bias) if c.ta else None,
        "ticker": c.ticker,
        "sector": c.sector,
        "direction": c.bias,
        "structure": c.structure,
        "expiration": c.expiration,
        "dte": c.dte,
        "legs": legs,
        "occ": occ,
        "width": width,
        "credit_mid": mid,
        "credit_natural": natural,
        "qty": qty,
        "max_loss": round(loss_per * qty, 2),
        "pop": round(pop, 2),
        "greeks": _greeks(spreads, qty),
        "iv_rank": c.iv_rank,
        "iv_rank_source": c.iv_rank_source,
        "em_pct": c.em_pct,
        "earnings": c.earnings,
        "reason": reason,
        "stop_at": credit_stop(mid, loss_per * qty, qty),
        "target_at": round(RULES.profit_target_pct_of_credit * mid * 100 * qty, 2),
    }, "ok"


def _usd(x: float) -> str:
    return ("+" if x >= 0 else "-") + f"${abs(x):.2f}"


def _legs_text(t: dict) -> str:
    st, L = t["structure"], t.get("legs") or {}
    if st == "bull_put":
        return f"Sell {L['short_put']:g} put / buy {L['long_put']:g} put"
    if st == "bear_call":
        return f"Sell {L['short_call']:g} call / buy {L['long_call']:g} call"
    if st == "iron_condor":
        return (f"Buy {L['long_put']:g}P / sell {L['short_put']:g}P / "
                f"sell {L['short_call']:g}C / buy {L['long_call']:g}C")
    if st == "bull_call":
        return f"Buy {L['long']:g} call / sell {L['short']:g} call"
    if st == "bear_put":
        return f"Buy {L['long']:g} put / sell {L['short']:g} put"
    if st == "butterfly":
        return f"Buy {L['lower']:g}C / sell 2x {L['center']:g}C / buy {L['upper']:g}C"
    if st in ("long_call", "long_put"):
        return f"Buy the {L['strike']:g} {st.split('_')[1]}"
    if st == "stock":
        return f"Buy {t['shares']} shares"
    return st


def ticket_text(t: dict) -> str:
    st = t["structure"]
    name = {"bull_put": "bull put", "bear_call": "bear call", "iron_condor": "iron condor", "bull_call": "bull call",
            "bear_put": "bear put", "butterfly": "call butterfly", "long_call": "call", "long_put": "put",
            "stock": "momentum stock"}.get(st, st)
    if st == "stock":
        return (f"{t['ticker']} {name} · hold until {t['hold_until']}\n"
                f"Buy {t['shares']} shares at ${t['price']:.2f} limit · stop {t['stop_price']:.2f} · "
                f"target {t['target_price']:.2f}\nMax loss ${t['max_loss']:.0f} · {t.get('liquidity', '')}\n"
                f"Why: {t['reason']}")
    price = t.get("price", t.get("credit_mid"))
    kind = t.get("kind", "credit")
    g = t.get("greeks") or {}
    pop = "" if t.get("pop") is None else f"POP about {round(t['pop'] * 100)}% · "
    ivr = "n/a" if t.get("iv_rank") is None else f"{t['iv_rank']:.0f}"
    return (
        f"{t['ticker']} {name} · exp {t['expiration']} ({t['dte']} DTE)\n"
        f"{_legs_text(t)} · qty {t['qty']}\n"
        f"Limit {kind} ${price:.2f} · max loss ${t['max_loss']:.0f}\n"
        f"{pop}IV rank {ivr} ({t.get('iv_rank_source', '')}) · exp move ±{t.get('em_pct')}%\n"
        f"Δ {g.get('delta', 0):+.2f} · Θ {_usd(g.get('theta', 0))}/day · vega {_usd(g.get('vega', 0))}\n"
        f"Exit: stop at -${abs(t['stop_at']):.0f}, target +${t['target_at']:.0f}, or by {t.get('exit_dte', 21)} DTE\n"
        f"Liquidity: {t.get('liquidity', 'n/a')}\n"
        f"Technicals: {t.get('technicals') or 'n/a'}\n"
        f"Why: {t['reason']}"
    )
