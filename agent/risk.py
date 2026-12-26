"""Subagent 3 (risk side) and the main agent's gate.

Everything here is plain arithmetic. No AI judgment can approve a trade
that these checks block.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .levels import credit_stop
from .config import ETFS, RULES, SLEEVES, TOTAL_RISK_PCT


def trade_cap(book_equity: float, sleeve: str = "credit") -> float:
    return round(book_equity * SLEEVES[sleeve]["risk_pct"], 2)


def _sleeve(p) -> str:
    return getattr(p, "sleeve", None) or "credit"


def gate(ticket: dict, open_positions: list, book_equity: float, liquidity_ok: bool = True) -> list[dict]:
    """Run the checks. Returns a list of {check, passed, detail}."""
    sleeve = ticket.get("sleeve", "credit")
    cfg = SLEEVES[sleeve]
    cap = trade_cap(book_equity, sleeve)
    mine = [p for p in open_positions if _sleeve(p) == sleeve]
    checks = []

    checks.append({"check": "1. Open slot", "passed": len(mine) < cfg["max_positions"],
                   "detail": f"{len(mine)} of {cfg['max_positions']} {cfg['label'].lower()} slots used"})

    checks.append({"check": "2. Max loss under cap", "passed": ticket["max_loss"] <= cap,
                   "detail": f"${ticket['max_loss']:.0f} vs ${cap:.0f} cap ({cfg['risk_pct'] * 100:.0f}%)"})

    clash = [p for p in mine if p.sector == ticket["sector"] and p.direction == ticket["direction"]]
    if ticket.get("sleeve") in ("zerodte", "orblong", "lev3x"):
        clash = []   # SPY and QQQ ORB trades may run together; one per ticker is enforced below
    # The same ticker in a different strategy is fine (an intraday ORB next to a 45-day swing).
    same = [p for p in mine if p.ticker == ticket["ticker"]]
    checks.append({"check": "3. Not correlated", "passed": not clash and not same,
                   "detail": (f"Same sector and direction as {clash[0].label()}" if clash else
                              f"Already holding {same[0].label()}" if same else
                              "Different sector or direction from open positions")})

    e = ticket.get("earnings")
    until = ticket.get("hold_until") or ticket.get("expiration")
    if ticket["ticker"] in ETFS or e == "none":
        ok, detail = True, "ETF, no earnings"
    elif e is None:
        ok, detail = False, "Earnings date unknown"
    else:
        ok, detail = e > until, f"Next earnings {e}"
    checks.append({"check": "4. No earnings before exit", "passed": ok, "detail": detail})

    label5 = "5. Beyond HTF level and expected-move buffer" if sleeve == "credit" else "5. Setup rules"
    checks.append({"check": label5, "passed": True, "detail": ticket.get("reason", "")})
    if ticket.get("technicals"):
        checks.append({"check": "5b. Technical confluence", "passed": True,
                       "detail": f"{ticket.get('ta_score')} pts. {ticket['technicals']}"})

    checks.append({"check": "6. Volume and bid/ask", "passed": liquidity_ok and ticket.get("liquidity_ok", True),
                   "detail": ticket.get("liquidity") or ("Passed" if liquidity_ok else "Failed liquidity filter")})

    total = sum(p.max_loss or 0 for p in open_positions) + ticket["max_loss"]
    limit = TOTAL_RISK_PCT * book_equity
    checks.append({"check": "7. Total account risk", "passed": total <= limit + 1e-9,
                   "detail": f"${total:.0f} at risk after this trade vs ${limit:.0f} limit "
                             f"({TOTAL_RISK_PCT * 100:.0f}%)"})
    from . import limits
    checks += limits.checks(ticket, open_positions, book_equity)
    return checks


def gate_passed(checks: list[dict]) -> bool:
    return all(c["passed"] for c in checks)


def only_slot_failed(checks: list[dict]) -> bool:
    failed = [c for c in checks if not c["passed"]]
    return len(failed) == 1 and failed[0]["check"].startswith("1.")


@dataclass
class PositionCheck:
    position: object
    price: float | None
    debit: float | None  # absolute price per unit to close the position now (options); share price for stock
    pnl: float | None
    pct_to_target: float | None
    pct_to_stop: float | None
    distance_pct: float | None  # distance from price to nearest short strike (credit spreads)
    alerts: list


def position_value(legs: list[dict], chain) -> float | None:
    """Mid value per unit: long legs count plus, short legs minus."""
    by_sym = {o.symbol: o for o in chain}
    by_strike = {(o.option_type, round(o.strike, 2)): o for o in chain}
    total = 0.0
    for leg in legs:
        o = by_sym.get(leg.get("occ")) if leg.get("occ") else None
        if o is None:
            o = by_strike.get((leg["type"], round(float(leg["strike"]), 2)))
        if o is None:
            return None
        sign = 1 if leg["side"] == "long" else -1
        total += sign * leg.get("ratio", 1) * o.mid
    return round(total, 4)


def current_debit(position, chain) -> float | None:
    """Cost to buy back a credit position, per share (kept for older callers)."""
    v = position_value(position.order_legs, chain)
    return None if v is None else round(max(-v, 0.0), 4)


def _levels(position) -> tuple[float, float, int]:
    stop = position.stop_at if position.stop_at is not None else credit_stop(position.credit, position.max_loss, position.qty)
    target = (position.target_at if position.target_at is not None
              else RULES.profit_target_pct_of_credit * position.credit * 100 * position.qty)
    exit_dte = position.exit_dte if position.exit_dte is not None else RULES.exit_dte
    return stop, target, exit_dte


def check_position(position, price: float | None, chain, next_earnings: str | None,
                   today: dt.date | None = None) -> PositionCheck:
    today = today or dt.date.today()
    stop, target, exit_dte = _levels(position)
    alerts = []

    if position.structure == "stock":
        entry = abs(position.entry_net) if position.entry_net is not None else position.credit
        shares = position.shares or position.qty
        pnl = None if price is None else round((price - entry) * shares, 2)
        if price is not None:
            if position.stop_price and price <= position.stop_price:
                alerts.append(("stop", f"STOP HIT on {position.label()}: {price:.2f} at or under the "
                                       f"{position.stop_price:.2f} stop. Sell it."))
            elif position.target_price and price >= position.target_price:
                alerts.append(("target", f"TARGET HIT on {position.label()}: {price:.2f}. Take the profit."))
        if position.hold_until and today.isoformat() >= position.hold_until:
            alerts.append(("time", f"{position.label()} reached its time limit. Exit per the plan."))
        elif getattr(position, "sleeve", None) == "lev3x":
            from zoneinfo import ZoneInfo
            now = dt.datetime.now(ZoneInfo("America/New_York"))
            from . import session
            if (now.hour, now.minute) >= session.at(15, 30):
                alerts.append(("time", f"{position.label()}: {session.label(15, 30)}, closing the same-day ETF trade."))
        elif getattr(position, "sleeve", None) == "momentum":
            # No overnight holds: cheap stocks gap against you while you can't get out.
            from zoneinfo import ZoneInfo
            now = dt.datetime.now(ZoneInfo("America/New_York"))
            from . import session
            if now.weekday() < 5 and session.at(15, 50) <= (now.hour, now.minute) < session.at(16, 0):
                alerts.append(("time", f"{position.label()}: 3:50 PM, momentum trades don't hold overnight."))
        if next_earnings and next_earnings != "none" and position.hold_until and next_earnings <= position.hold_until:
            alerts.append(("earnings", f"{position.label()}: earnings {next_earnings} before the planned exit."))
        pct_t = round(100 * pnl / target, 0) if pnl is not None and target else None
        pct_s = round(100 * pnl / stop, 0) if pnl is not None and pnl < 0 and stop else 0
        return PositionCheck(position, price, price, pnl, pct_t, pct_s, None, alerts)

    legs = position.order_legs
    value = position_value(legs, chain) if chain else None
    entry_net = position.entry_net if position.entry_net is not None else position.credit
    pnl = None if value is None else round((entry_net + value) * 100 * position.qty, 2)
    close_price = None if value is None else round(abs(value), 4)

    pct_t = pct_s = None
    if pnl is not None:
        pct_t = round(100 * pnl / target, 0) if target else None
        pct_s = round(100 * pnl / stop, 0) if pnl < 0 and stop else 0
        if pnl <= stop:
            alerts.append(("stop", f"STOP HIT on {position.label()}: P&L ${pnl:.0f} vs stop ${stop:.0f}. Close it."))
        elif pnl >= target:
            alerts.append(("target", f"TARGET HIT on {position.label()}: +${pnl:.0f}. Close to lock it in."))

    if getattr(position, "sleeve", None) in ("zerodte", "orblong"):
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo("America/New_York"))
        from . import session
        if now.date() > dt.date.fromisoformat(position.expiration) or (now.hour, now.minute) >= session.at(15, 30):
            alerts.append(("time", f"{position.label()}: {session.label(15, 30)}, closing the same-day trade."))

    if (getattr(position, "sleeve", None) in ("swing", "credit") and position.hold_until
            and today.isoformat() >= position.hold_until):
        alerts.append(("time", f"{position.label()} reached its time limit. Closing it."))

    dte = (dt.date.fromisoformat(position.expiration) - today).days
    if dte <= exit_dte:
        alerts.append(("dte", f"{position.label()} is at {dte} DTE. Exit or roll per the {exit_dte}-day rule."))

    if next_earnings and next_earnings != "none" and next_earnings <= position.expiration:
        alerts.append(("earnings", f"{position.label()}: earnings {next_earnings} before expiration. Close before it."))

    dist = None
    shorts = [x for x in legs if x["side"] == "short"]
    if price and position.structure in ("bull_put", "bear_call", "iron_condor") and shorts:
        ds = [((price - x["strike"]) if x["type"] == "put" else (x["strike"] - price)) / price for x in shorts]
        dist = round(100 * min(ds), 1)
        if dist <= 0:
            alerts.append(("breach", f"{position.label()}: price {price:.2f} is through the short strike."))

    return PositionCheck(position, price, close_price, pnl, pct_t, pct_s, dist, alerts)
