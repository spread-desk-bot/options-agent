"""Scaled exits: take profit in pieces and trail the stop up behind them.

R is the trade's initial risk: entry minus stop for a stock, the stop's dollar loss per contract
for options.

    Stage 1 at +1R: sell 40% of the original size, stop to breakeven.
    Stage 2 at +2R: sell 20%, stop up to the stage-1 level.
    Stage 3 at +3R: sell 20%, stop up to the stage-2 level.
    The last 20% runs with a stop 1R under its best level, until it's stopped, hits the cap
    or reaches the time limit.

Spreads can't gain past their max profit, so their stages sit at the lower of kR and 35%, 60%,
85% of the max profit, with the cap at 95%. Positions too small to split (1 or 2 contracts,
or a stock sale that would round to zero) still get the stop ladder, just without the sells.

Credit spreads are different: the most they can make is the credit (1R). They get one stage at
25% of the credit (sell 40% when there are 3+ contracts, stop to breakeven) and the existing 50%
target closes the rest.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

SELL = (0.40, 0.20, 0.20)
SPREAD_STAGE_FRAC = (0.35, 0.60, 0.85)
SPREAD_CAP_FRAC = 0.95
STOCK_CAP_R = 5
LONG_CAP_R = 6          # long options: R is half the premium, so 6R is +300%
CREDIT_STAGE_FRAC = 0.25
MIN_SPLIT_CONTRACTS = 3


@dataclass
class Sell:
    qty: int
    stage: int


def units(p) -> int:
    return int(p.shares or p.qty) if p.structure == "stock" else int(p.qty)


def is_credit(p) -> bool:
    return (p.kind or "credit") == "credit" and p.structure != "stock"


def init(p) -> dict:
    """Field updates the first time a position is seen open (empty if it already has a ladder)."""
    if p.orig_qty:
        return {}
    n = units(p)
    if p.structure == "stock":
        entry = abs(p.entry_net) if p.entry_net is not None else p.credit
        r = (entry - p.stop_price) if p.stop_price else entry * 0.08
        return {"orig_qty": n, "r_unit": round(r, 4), "peak": entry, "tp_stage": 0, "realized_partial": 0.0,
                "target_price": round(entry + STOCK_CAP_R * r, 2)}
    if is_credit(p):
        return {"orig_qty": n, "r_unit": round(p.credit * 100, 2), "peak": 0.0, "tp_stage": 0,
                "realized_partial": 0.0}
    r = abs(p.stop_at or 0) / max(n, 1)
    upd = {"orig_qty": n, "r_unit": round(r, 2), "peak": 0.0, "tp_stage": 0, "realized_partial": 0.0}
    if p.max_profit:
        upd["target_at"] = round(SPREAD_CAP_FRAC * p.max_profit, 2)
    elif p.structure in ("long_call", "long_put"):
        upd["target_at"] = round(LONG_CAP_R * r * n, 2)
    return upd


def stage_levels(p) -> list[float]:
    """Stage thresholds: share prices for stocks, P&L per contract for options."""
    r = p.r_unit or 0
    if r <= 0:
        return []
    if p.structure == "stock":
        entry = abs(p.entry_net) if p.entry_net is not None else p.credit
        return [round(entry + k * r, 4) for k in (1, 2, 3)]
    if is_credit(p):
        return [round(CREDIT_STAGE_FRAC * p.credit * 100, 2)]
    out = [k * r for k in (1, 2, 3)]
    if p.max_profit:
        mp = p.max_profit / max(units(p), 1)
        out = [min(lv, f * mp) for lv, f in zip(out, SPREAD_STAGE_FRAC)]
    return [round(x, 2) for x in out]


def step(p, price: float | None, pnl_total: float | None) -> tuple[dict, list[Sell], list[str]]:
    """Advance the ladder with the latest price. Returns (field updates, sells, notes).
    Field updates already account for the sells (smaller size, moved stop)."""
    n = units(p)
    if n <= 0:
        return {}, [], []
    if p.structure == "stock":
        if price is None:
            return {}, [], []
        measure = price
        entry = abs(p.entry_net) if p.entry_net is not None else p.credit
    else:
        if pnl_total is None:
            return {}, [], []
        measure = pnl_total / n
        entry = 0.0
    lv = stage_levels(p)
    if not lv:
        return {}, [], []
    upd, sells, notes = {}, [], []
    peak = max(p.peak if p.peak is not None else measure, measure)
    if peak != p.peak:
        upd["peak"] = round(peak, 4)
    stage = p.tp_stage or 0
    left = n
    split = p.structure == "stock" or (p.orig_qty or n) >= MIN_SPLIT_CONTRACTS
    new_stop = None
    while stage < len(lv) and measure >= lv[stage]:
        stage += 1
        q = math.floor((p.orig_qty or n) * SELL[stage - 1]) if split else 0
        q = min(q, left - 1)
        if q > 0:
            sells.append(Sell(q, stage))
            left -= q
        new_stop = entry if stage == 1 else lv[stage - 2]
        what = f"sold {q} ({int(SELL[stage - 1] * 100)}%)" if q > 0 else "too small to split"
        notes.append(f"TP{stage} hit on {p.label()}: {what}, stop up to "
                     f"{_fmt(p, new_stop)}.")
    if stage != (p.tp_stage or 0):
        upd["tp_stage"] = stage
    # Runner: once every stage is done, trail 1R under the best level (not for credit spreads).
    if stage >= len(lv) and not is_credit(p) and len(lv) == 3:
        trail = peak - (p.r_unit or 0)
        new_stop = max(new_stop if new_stop is not None else -math.inf, trail)
    if new_stop is not None:
        if p.structure == "stock":
            cur = p.stop_price or -math.inf
            if new_stop > cur + 1e-9:
                upd["stop_price"] = round(new_stop, 2)
        else:
            cur_per = (p.stop_at / n) if p.stop_at is not None else -math.inf
            per = max(cur_per, new_stop)
            if per > cur_per + 1e-9 or left != n:
                upd["stop_at"] = round(per * left, 2)
    elif left != n and p.structure != "stock" and p.stop_at is not None:
        upd["stop_at"] = round(p.stop_at / n * left, 2)
    return upd, sells, notes


def _fmt(p, v: float) -> str:
    if p.structure == "stock":
        return f"${v:.2f}"
    return "breakeven" if abs(v) < 1e-9 else f"{'+' if v >= 0 else '-'}${abs(v):.0f} a contract"
