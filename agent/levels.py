"""Exit levels for every strategy, in one place.

All amounts are dollars of P&L for the whole position (negative = loss).
"""
from __future__ import annotations

from .config import RULES

# Exit rules per structure family
CREDIT = {"stop_pct_of_max_loss": RULES.stop_loss_pct_of_max_loss,
          "target_pct_of_credit": RULES.profit_target_pct_of_credit, "exit_dte": RULES.exit_dte}
DEBIT = {"stop_pct_of_debit": 0.50, "target_pct_of_max_profit": 0.50, "exit_dte": 21}
FLY = {"stop_pct_of_debit": 0.50, "target_pct_of_debit": 0.50, "exit_dte": 7}
LONG = {"stop_pct_of_premium": 0.50, "target_pct_of_premium": 1.00, "exit_dte": 14}
ZERO_DTE = {"stop_pct_of_debit": 0.50, "cap_pct_of_max_profit": 0.95, "exit_dte": -1}  # time exit is 3:30 PM
# SPY breakouts rarely dip far, so a tighter stop cost nothing in the backtest (+0.47R vs +0.42R);
# QQQ's tighter stop got shaken out (+0.17R vs +0.38R), so QQQ keeps -50%.
ZERO_DTE_STOP = {"SPY": 0.30}
SWING = {"stop_pct_of_debit": 0.50, "target_pct_of_debit": 1.00, "cap_pct_of_max_profit": 0.95, "exit_dte": 10}

CREDIT_STRUCTS = {"bull_put", "bear_call", "iron_condor"}


def credit_stop(credit: float, max_loss: float, qty: int = 1) -> float:
    """Stop for a credit trade in P&L dollars (negative): down 1x the credit or 50% of max loss,
    whichever is hit first."""
    by_credit = RULES.stop_loss_mult_of_credit * credit * 100 * qty
    by_max = RULES.stop_loss_pct_of_max_loss * max_loss
    return round(-min(by_credit, by_max), 2)
DEBIT_STRUCTS = {"bull_call", "bear_put"}


def levels(structure: str, entry: float, qty: int = 1, width: float = 0.0,
           shares: int = 0, stop_price: float = 0.0, target_price: float = 0.0, sleeve: str | None = None,
           ticker: str | None = None) -> dict:
    """entry is the absolute fill per unit: credit received, debit paid, option premium or share price."""
    if sleeve == "zerodte" and structure in DEBIT_STRUCTS:
        max_loss = round(entry * 100 * qty, 2)
        max_profit = round((width - entry) * 100 * qty, 2)
        # No profit target (the backtest's best exit): the spread rides to 3:30 PM unless it's
        # nearly at full value.
        return {"max_loss": max_loss, "max_profit": max_profit,
                "stop_at": round(-ZERO_DTE_STOP.get(ticker, ZERO_DTE["stop_pct_of_debit"]) * max_loss, 2),
                "target_at": round(ZERO_DTE["cap_pct_of_max_profit"] * max_profit, 2),
                "exit_dte": ZERO_DTE["exit_dte"], "entry_net": -entry}
    if sleeve == "orblong" and structure in ("long_call", "long_put"):
        # Same-day call/put on the ORB signal: stop at half the premium, no real cap, out by 3:30 PM.
        max_loss = round(entry * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": None, "stop_at": round(-0.5 * max_loss, 2),
                "target_at": round(20 * max_loss, 2), "exit_dte": -1, "entry_net": -entry}
    if sleeve == "swing" and structure in DEBIT_STRUCTS:
        max_loss = round(entry * 100 * qty, 2)
        max_profit = round((width - entry) * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": max_profit,
                "stop_at": round(-SWING["stop_pct_of_debit"] * max_loss, 2),
                "target_at": round(min(SWING["target_pct_of_debit"] * max_loss,
                                       SWING["cap_pct_of_max_profit"] * max_profit), 2),
                "exit_dte": SWING["exit_dte"], "entry_net": -entry}
    if structure in CREDIT_STRUCTS:
        max_loss = round((width - entry) * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": round(entry * 100 * qty, 2),
                "stop_at": credit_stop(entry, max_loss, qty),
                "target_at": round(CREDIT["target_pct_of_credit"] * entry * 100 * qty, 2),
                "exit_dte": CREDIT["exit_dte"], "entry_net": entry}
    if structure in DEBIT_STRUCTS:
        max_loss = round(entry * 100 * qty, 2)
        max_profit = round((width - entry) * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": max_profit,
                "stop_at": round(-DEBIT["stop_pct_of_debit"] * max_loss, 2),
                "target_at": round(DEBIT["target_pct_of_max_profit"] * max_profit, 2),
                "exit_dte": DEBIT["exit_dte"], "entry_net": -entry}
    if structure == "butterfly":
        max_loss = round(entry * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": round((width - entry) * 100 * qty, 2),
                "stop_at": round(-FLY["stop_pct_of_debit"] * max_loss, 2),
                "target_at": round(FLY["target_pct_of_debit"] * max_loss, 2),
                "exit_dte": FLY["exit_dte"], "entry_net": -entry}
    if structure in ("long_call", "long_put"):
        max_loss = round(entry * 100 * qty, 2)
        return {"max_loss": max_loss, "max_profit": None,
                "stop_at": round(-LONG["stop_pct_of_premium"] * max_loss, 2),
                "target_at": round(LONG["target_pct_of_premium"] * max_loss, 2),
                "exit_dte": LONG["exit_dte"], "entry_net": -entry}
    if structure == "stock":
        max_loss = round((entry - stop_price) * shares, 2)
        return {"max_loss": max_loss, "max_profit": None, "stop_at": -max_loss,
                "target_at": round((target_price - entry) * shares, 2), "exit_dte": None, "entry_net": -entry}
    raise ValueError(f"Unknown structure {structure}")
