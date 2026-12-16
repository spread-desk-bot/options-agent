"""Volume and bid/ask checks shared by every strategy."""
from __future__ import annotations

from statistics import mean

from .config import LIQ


def rel_volume(bars: list[dict], n: int = 20) -> float | None:
    """Latest day's volume divided by the average of the n days before it."""
    if len(bars) < n + 1:
        return None
    prev = [float(b.get("volume") or 0) for b in bars[-n - 1:-1]]
    base = mean(prev) if prev else 0
    return round(float(bars[-1].get("volume") or 0) / base, 2) if base else None


def leg_spread_ok(o) -> bool:
    if o.bid <= 0 or o.ask <= o.bid:
        return False
    mid = (o.bid + o.ask) / 2
    pct = LIQ.max_leg_spread_pct_cheap if mid < 0.50 else LIQ.max_leg_spread_pct
    return (o.ask - o.bid) <= max(LIQ.max_leg_spread_abs, pct * mid) + 1e-9


def leg_check(o, key: bool) -> tuple[bool, str]:
    """key=True for the leg the trade depends on most (short leg of a credit spread, long leg of a debit)."""
    if o.bid <= 0:
        return False, f"{o.strike:g} has no bid"
    if not leg_spread_ok(o):
        return False, f"{o.strike:g} bid/ask too wide ({o.bid:.2f}/{o.ask:.2f})"
    min_oi = LIQ.min_leg_oi if key else LIQ.min_other_leg_oi
    if o.open_interest < min_oi:
        return False, f"{o.strike:g} open interest {o.open_interest} under {min_oi}"
    if key and o.volume < LIQ.min_key_leg_volume:
        return False, f"{o.strike:g} traded only {o.volume} contracts today"
    return True, ""


def legs_summary(legs: list) -> str:
    """Short text for the gate: open interest, volume and bid/ask of each leg."""
    parts = []
    for o in legs:
        parts.append(f"{o.strike:g}{o.option_type[0].upper()} OI {o.open_interest} vol {o.volume} "
                     f"{o.bid:.2f}/{o.ask:.2f}")
    return "; ".join(parts)
