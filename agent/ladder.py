"""Scaled exits: take profit in pieces as the trade gains, and trail the stop up behind them.

Stages are set by how much the trade is up from the entry:

    Stocks:   +10%, +20%, +30% on the share price.
    Options:  +25%, +50%, +75% on the premium paid (a $0.40 debit is +$10, +$20, +$30 a contract).

    Stage 1: sell 40% of the original size, stop to breakeven.
    Stage 2: sell 20%, stop up to the stage-1 level.
    Stage 3: sell 20%, stop up to the stage-2 level.
    The last 20% runs with a trailing stop (10% under the best price for stocks, 25% of the
    premium under the best P&L for options) until it's stopped, hits the cap or the time limit.

Spreads can't gain past their max profit, so their stages sit at the lower of the % gain and
35%, 60%, 85% of the max profit, with the cap at 95%. Positions too small to split (1 or 2
contracts, or a stock sale that would round to zero) still get the stop ladder, just without
the sells.

Credit spreads are different: the most they can make is the credit. They get one stage at 25%
of the credit (sell 40% when there are 3+ contracts, stop to breakeven) and the existing 50%
target closes the rest.

r_unit holds the step size: 10% of the entry price for stocks, 25% of the premium (in dollars a
contract) for options. It doubles as the runner's trail distance.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

SELL = (0.40, 0.20, 0.20)
STOCK_STEP = 0.10        # stages at +10/+20/+30%, runner trails 10% under its high
STOCK_CAP = 0.50         # close everything at +50%
OPTION_STEP = 0.25       # stages at +25/+50/+75% of the premium
LONG_CAP = 2.00          # long calls/puts: close everything at +200%
SPREAD_STAGE_FRAC = (0.35, 0.60, 0.85)
SPREAD_CAP_FRAC = 0.95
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


def _entry(p) -> float:
    return abs(p.entry_net) if p.entry_net is not None else p.credit


def step_size(p) -> float:
    if p.structure == "stock":
        return round(_entry(p) * STOCK_STEP, 4)
    if is_credit(p):
        return round(p.credit * 100, 2)
    return round(_entry(p) * 100 * OPTION_STEP, 2)


def init(p) -> dict:
    """Field updates the first time a position is seen open, or when its ladder predates the
    % gain stages (keeps any stage already reached). Empty when nothing needs changing."""
    r = step_size(p)
    if p.orig_qty and p.r_unit is not None and abs(p.r_unit - r) < 1e-3:
        return {}
    n = units(p)
    upd = {"r_unit": r}
    if not p.orig_qty:
        upd.update({"orig_qty": n, "tp_stage": 0, "realized_partial": 0.0,
                    "peak": _entry(p) if p.structure == "stock" else 0.0})
    if p.structure == "stock":
        upd["target_price"] = round(_entry(p) * (1 + STOCK_CAP), 2)
    elif is_credit(p):
        pass
    elif p.max_profit:
        upd["target_at"] = round(SPREAD_CAP_FRAC * p.max_profit, 2)
    elif p.structure in ("long_call", "long_put"):
        upd["target_at"] = round(LONG_CAP * _entry(p) * 100 * n, 2)
    return upd


def stage_levels(p) -> list[float]:
    """Stage thresholds: share prices for stocks, P&L per contract for options."""
    if p.structure == "stock":
        entry = _entry(p)
        return [round(entry * (1 + k * STOCK_STEP), 4) for k in (1, 2, 3)]
    if is_credit(p):
        return [round(CREDIT_STAGE_FRAC * p.credit * 100, 2)]
    r = _entry(p) * 100 * OPTION_STEP
    if r <= 0:
        return []
    out = [k * r for k in (1, 2, 3)]
    if p.max_profit:
        mp = p.max_profit / max(units(p), 1)   # max_profit shrinks with each partial sale
        out = [min(lv, f * mp) for lv, f in zip(out, SPREAD_STAGE_FRAC)]
    return [round(x, 2) for x in out]


def next_pct(p) -> float | None:
    """The next stage as a % gain on the entry (stocks) or premium (options), for the dashboard."""
    lv, st = stage_levels(p), p.tp_stage or 0
    if st >= len(lv):
        return None
    base = _entry(p) if p.structure == "stock" else (p.credit if is_credit(p) else _entry(p)) * 100
    if not base:
        return None
    gain = lv[st] - _entry(p) if p.structure == "stock" else lv[st]
    return round(gain / base * 100)


def trail_level(p, peak: float) -> float:
    if p.structure == "stock":
        return peak * (1 - STOCK_STEP)
    return peak - (p.r_unit or step_size(p))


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
        entry = _entry(p)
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
    # Runner: once every stage is done, trail under the best level (not for credit spreads).
    if stage >= len(lv) and not is_credit(p) and len(lv) == 3:
        trail = trail_level(p, peak)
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


# ---------- ORB: one take-profit, then breakeven ----------
ORB_TP1 = 1.00      # +100% of the debit (backtest: selling a third there cost nothing vs holding all)


def orb_step(p, pnl_total: float | None) -> tuple[dict, list[Sell], list[str]]:
    """Once an ORB spread is up 100%, sell a third of the contracts (1 of 2, none of 1) and move
    the stop on the rest to breakeven. The rest rides to the cap or 3:30 PM."""
    if p.tp_stage or pnl_total is None or not p.max_loss:
        return {}, [], []
    if pnl_total < ORB_TP1 * p.max_loss:
        return {}, [], []
    n = units(p)
    sell = n // 3 if n >= 3 else (1 if n == 2 else 0)
    upd = {"tp_stage": 1, "stop_at": 0.0, "orig_qty": p.orig_qty or n}
    if sell:
        upd["qty"] = n - sell
    note = (f"TP1 on {p.label()}: up {100 * pnl_total / p.max_loss:.0f}%. "
            + (f"Sold {sell} of {n}, " if sell else "") + "stop moved to breakeven on the rest.")
    return upd, ([Sell(sell, 1)] if sell else []), [note]


# ---------- SPY ORB call/put: half off at +50% ----------
ORB_LONG_TP1 = 0.50   # backtest: half at +50%, rest at breakeven: +0.41R with 61 to 63% winners,
                      # against +0.9R but only 37 to 39% winners holding everything


def orb_long_step(p, pnl_total: float | None) -> tuple[dict, list[Sell], list[str]]:
    """At +50% sell half the contracts and move the stop on the rest to breakeven. A single
    contract is sold whole at +50%."""
    if p.tp_stage or pnl_total is None or not p.max_loss:
        return {}, [], []
    if pnl_total < ORB_LONG_TP1 * p.max_loss:
        return {}, [], []
    n = units(p)
    if n == 1:
        # Nothing to split: make +50% the target, so the normal exit sells the whole contract.
        return ({"tp_stage": 1, "target_at": round(ORB_LONG_TP1 * p.max_loss, 2), "orig_qty": p.orig_qty or 1},
                [], [f"TP1 on {p.label()}: up {100 * pnl_total / p.max_loss:.0f}%, selling the single contract."])
    sell = n // 2
    upd = {"tp_stage": 1, "stop_at": 0.0, "orig_qty": p.orig_qty or n}
    if sell < n:
        upd["qty"] = n - sell
    note = (f"TP1 on {p.label()}: up {100 * pnl_total / p.max_loss:.0f}%. Sold {sell} of {n}"
            + (", stop moved to breakeven on the rest." if sell < n else "."))
    return upd, [Sell(sell, 1)], [note]
