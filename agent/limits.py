"""Position limits for the same-day ORB trades (SPY/QQQ spreads, SPY calls/puts, 3x ETFs).

One breakout can open three trades on the same move, and SPY and QQQ usually break the same way,
so the limits count risk per signal and per direction, not per trade:
  - one breakout (all its trades together): SIGNAL_RISK_PCT of the account
  - SPY and QQQ in the same direction, together: SAME_DIR_RISK_PCT
  - everything open: TOTAL_RISK_PCT
  - at most MAX_SAMEDAY_OPEN same-day trades open at once
"Risk" is each position's max loss: the debit for options, the distance to the stop for ETF shares.
"""
from __future__ import annotations

from .config import (MAX_SAMEDAY_OPEN, SAME_DIR_RISK_PCT, SAMEDAY_SLEEVES, SIGNAL_RISK_PCT,
                     TOTAL_RISK_PCT)

# 3x ETF -> (the index whose signal it trades, True if it goes up with the index)
LEV_SIGNAL = {"UPRO": ("SPY", True), "SPXU": ("SPY", False), "TQQQ": ("QQQ", True), "SQQQ": ("QQQ", False)}


def _get(x, k):
    return x.get(k) if isinstance(x, dict) else getattr(x, k, None)


def is_sameday(x) -> bool:
    return _get(x, "sleeve") in SAMEDAY_SLEEVES


def signal_of(x) -> tuple[str, bool] | None:
    """(signal ticker, bullish?) of a same-day trade or ticket; None for anything else."""
    if not is_sameday(x):
        return None
    tk = _get(x, "ticker")
    if tk in LEV_SIGNAL:
        return LEV_SIGNAL[tk]
    return tk, _get(x, "direction") == "bullish"


def _risk(x) -> float:
    return float(_get(x, "max_loss") or 0)


def room(items, equity: float, ticker: str, bull: bool) -> dict:
    """Dollars still allowed for a new trade on `ticker`'s breakout in direction `bull`.
    `items` = open positions plus tickets already planned in this run."""
    items = list(items)
    same = [x for x in items if is_sameday(x)]
    sig_used = sum(_risk(x) for x in same if signal_of(x)[0] == ticker)
    dir_used = sum(_risk(x) for x in same if signal_of(x)[1] == bull)
    tot_used = sum(_risk(x) for x in items)
    left = {"signal": SIGNAL_RISK_PCT * equity - sig_used,
            "direction": SAME_DIR_RISK_PCT * equity - dir_used,
            "total": TOTAL_RISK_PCT * equity - tot_used}
    return {"dollars": round(max(0.0, min(left.values())), 2), "count": len(same),
            "slots_left": max(0, MAX_SAMEDAY_OPEN - len(same)), **{k: round(v, 2) for k, v in left.items()}}


def checks(ticket: dict, open_positions, equity: float) -> list[dict]:
    """Gate checks for a same-day ticket (empty for any other strategy)."""
    sig = signal_of(ticket)
    if not sig:
        return []
    tk, bull = sig
    r = room(open_positions, equity, tk, bull)
    ml = _risk(ticket)
    way = "up" if bull else "down"
    return [
        {"check": "8. Same-day trades open", "passed": r["count"] < MAX_SAMEDAY_OPEN,
         "detail": f"{r['count']} of {MAX_SAMEDAY_OPEN} open"},
        {"check": "9. Risk on this breakout", "passed": ml <= r["signal"] + 1e-9,
         "detail": f"${ml:.0f} vs ${max(r['signal'], 0):.0f} left of {SIGNAL_RISK_PCT * 100:.0f}% "
                   f"(${SIGNAL_RISK_PCT * equity:.0f}) for the {tk} breakout"},
        {"check": "10. Risk on SPY+QQQ the same way", "passed": ml <= r["direction"] + 1e-9,
         "detail": f"${ml:.0f} vs ${max(r['direction'], 0):.0f} left of {SAME_DIR_RISK_PCT * 100:.0f}% "
                   f"(${SAME_DIR_RISK_PCT * equity:.0f}) for breakouts {way}"},
    ]
