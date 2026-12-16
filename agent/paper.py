"""Paper trading in the Tradier sandbox, for every strategy sleeve.

The bot places, tracks and closes its own orders against Tradier's virtual account.
Positions are sized as if the account were the real one (starting capital plus
deposits plus realized P&L), not the sandbox's $100,000.

Safety: this module refuses to run unless TRADIER_ENV is "sandbox".
"""
from __future__ import annotations

import json
import math

from .config import ETFS
from .levels import levels

MIN_STOP_PCT = 0.04  # matches momentum.STOP_RANGE[0]


def reanchor(planned: float | None, fill: float, stop: float | None, target: float | None):
    """Keep a stock's stop and target the same % away from the actual fill as they were
    from the planned entry. The sandbox can fill away from the live price the plan used,
    which would otherwise leave the stop a cent away (or on the wrong side)."""
    if not planned or not fill or stop is None:
        return stop, target
    stop_pct = max((planned - stop) / planned, MIN_STOP_PCT)
    new_stop = round(fill * (1 - stop_pct), 2)
    new_target = round(fill * (1 + (target - planned) / planned), 2) if target else target
    return new_stop, new_target

DONE_BAD = ("canceled", "cancelled", "expired", "rejected", "error")


def tick_for(ticker: str) -> float:
    return 0.01 if ticker in ETFS else 0.05


def round_credit(x: float, tick: float) -> float:
    """Round a price we receive down to a valid tick (never ask for more than the market)."""
    return round(max(tick, math.floor(round(x / tick, 6)) * tick), 2)


def round_debit(x: float, tick: float) -> float:
    """Round a price we pay up to a valid tick."""
    return round(max(tick, math.ceil(round(x / tick, 6)) * tick), 2)


def width_of(legs: dict) -> float:
    if "short_put" in legs and "long_put" in legs:
        return round(abs(legs["short_put"] - legs["long_put"]), 2)
    return round(abs(legs["long_call"] - legs["short_call"]), 2)


def _open_side(leg: dict) -> str:
    return "buy_to_open" if leg["side"] == "long" else "sell_to_open"


def _close_side(leg: dict) -> str:
    return "sell_to_close" if leg["side"] == "long" else "buy_to_close"


def entry_legs(occ: dict) -> list[tuple[str, str]]:
    """Credit spreads described the old way: {short_put: OCC, long_put: OCC, ...}."""
    out = []
    for key in ("long_put", "short_put", "short_call", "long_call"):
        if occ.get(key):
            out.append((occ[key], "sell_to_open" if key.startswith("short") else "buy_to_open"))
    return out


def exit_legs(occ: dict) -> list[tuple[str, str]]:
    out = []
    for key in ("long_put", "short_put", "short_call", "long_call"):
        if occ.get(key):
            out.append((occ[key], "buy_to_close" if key.startswith("short") else "sell_to_close"))
    return out


def order_legs_of(t: dict) -> list[dict]:
    """Generic legs for a ticket; credit tickets built before this release only carry `occ`."""
    if t.get("order_legs"):
        return t["order_legs"]
    out = []
    for key in ("long_put", "short_put", "short_call", "long_call"):
        if (t.get("occ") or {}).get(key):
            out.append({"occ": t["occ"][key], "type": key.split("_")[1], "strike": t["legs"][key],
                        "side": key.split("_")[0], "ratio": 1})
    return out


class Paper:
    def __init__(self, md, journal, env: str):
        if env != "sandbox":
            raise RuntimeError("Paper mode only runs against the Tradier sandbox (TRADIER_ENV=sandbox).")
        self.md = md
        self.j = journal

    def account(self) -> str:
        # Looked up once per run and kept in memory only: the account number never goes in the
        # journal, which is committed to a public repo.
        if not getattr(self, "_acct", None):
            self._acct = self.md.account_id()
        return self._acct

    def _label(self, pid: int, fallback: str) -> str:
        return next((x.label() for x in self.j.open_positions() if x.id == pid), fallback)

    # ---------- entries ----------
    def enter(self, t: dict) -> str:
        sleeve = t.get("sleeve", "credit")
        structure = t["structure"]
        tick = tick_for(t["ticker"])
        acct = self.account()
        common = dict(ticker=t["ticker"], structure=structure, direction=t["direction"], sector=t["sector"],
                      status="pending", mode="paper", sleeve=sleeve)

        if structure == "stock":
            shares = int(t["shares"])
            price = round(t["price"], 2)
            order = self.md.place_equity(acct, t["ticker"], "buy", shares, price, tag=f"desk-{t['ticker'].lower()}")
            oid = self._oid(order)
            lv = levels("stock", price, shares=shares, stop_price=t["stop_price"], target_price=t["target_price"])
            pid = self.j.add_position(**common, expiration=t["hold_until"], credit=price, qty=shares, shares=shares,
                                      max_loss=lv["max_loss"], open_order_id=oid, limit_price=price, kind="stock",
                                      entry_net=-price, stop_price=t["stop_price"], target_price=t["target_price"],
                                      hold_until=t["hold_until"], stop_at=lv["stop_at"], target_at=lv["target_at"],
                                      legs_json="[]")
            label = self._label(pid, t["ticker"])
            self.j.event("Main agent", f"Paper buy placed: {label} at ${price:.2f}")
            return (f"PAPER BUY #{pid}: {label} at ${price:.2f} limit. Stop {t['stop_price']:.2f}, "
                    f"target {t['target_price']:.2f}. Max loss ${lv['max_loss']:.0f}.")

        legs = order_legs_of(t)
        if not legs or not all(x.get("occ") for x in legs):
            raise RuntimeError("Ticket has no option symbols")
        qty = int(t["qty"])
        kind = t.get("kind") or ("credit" if structure in ("bull_put", "bear_call", "iron_condor") else "debit")
        raw = t.get("price", t.get("credit_mid"))
        price = round_credit(raw, tick) if kind == "credit" else round_debit(raw, tick)
        if len(legs) == 1:
            order = self.md.place_option(acct, t["ticker"], legs[0]["occ"], "buy_to_open", qty, price,
                                         tag=f"desk-{t['ticker'].lower()}")
        else:
            order = self.md.place_spread(acct, t["ticker"],
                                         [(x["occ"], _open_side(x), qty * x.get("ratio", 1)) for x in legs],
                                         qty, price, kind, tag=f"desk-{t['ticker'].lower()}")
        oid = self._oid(order)
        width = t.get("width") or 0
        lv = levels(structure, price, qty=qty, width=width, sleeve=sleeve)
        strikes = t.get("legs") if structure in ("bull_put", "bear_call", "iron_condor") else {}
        pid = self.j.add_position(**common, expiration=t["expiration"], credit=price, qty=qty,
                                  max_loss=lv["max_loss"], max_profit=lv["max_profit"], open_order_id=oid,
                                  limit_price=price, kind=kind, legs_json=json.dumps(legs),
                                  occ=json.dumps(t.get("occ") or {}), entry_net=lv["entry_net"],
                                  stop_at=lv["stop_at"], target_at=lv["target_at"], exit_dte=lv["exit_dte"],
                                  width=width, **(strikes or {}))
        label = self._label(pid, t["ticker"])
        self.j.event("Main agent", f"Paper order placed: {label} at ${price:.2f} {kind}")
        return (f"PAPER ORDER #{pid}: {label}, exp {t['expiration']}, x{qty}, limit ${price:.2f} {kind} "
                f"(good for today). Max loss ${lv['max_loss']:.0f}.")

    def _rest_stop(self, acct: str, pid: int, ticker: str, shares: int, stop: float) -> str:
        try:
            o = self.md.place_stop(acct, ticker, shares, stop, tag=f"desk-stop-{pid}")
            oid = str(o.get("id") or "")
            if oid:
                self.j.update_position(pid, stop_order_id=oid)
                return f"Resting stop at ${stop:.2f} is in at the broker."
        except Exception as e:
            print(f"Resting stop for #{pid} not accepted: {e}")
        return "The broker didn't take a resting stop, so the bot's 5-minute check is the stop."

    def _cancel_quiet(self, acct: str, oid: str) -> None:
        try:
            self.md.cancel_order(acct, oid)
        except Exception as e:
            print(f"Cancel {oid}: {e}")

    @staticmethod
    def _oid(order: dict) -> str:
        oid = str(order.get("id") or "")
        if not oid:
            raise RuntimeError(f"Tradier did not return an order id: {order}")
        return oid

    # ---------- exits ----------
    def exit(self, check, reason: str, session: str | None = None, limit: float | None = None) -> str | None:
        """session "pre"/"post" (stocks only): sell with a limit order in the extended session."""
        p = check.position
        if p.status != "open" or p.mode != "paper":
            return None
        acct = self.account()
        tick = tick_for(p.ticker)
        if p.structure == "stock":
            if p.stop_order_id:
                # Pull the resting stop first so the shares can't be sold twice.
                try:
                    o = self.md.get_order(acct, p.stop_order_id)
                    if str(o.get("status", "")).lower() == "filled":
                        return None  # the stop already sold it; sync() records the close
                except Exception:
                    pass
                self._cancel_quiet(acct, p.stop_order_id)
                self.j.update_position(p.id, stop_order_id=None)
            if session and limit:
                order = self.md.place_equity(acct, p.ticker, "sell", p.shares or p.qty, round(limit, 2),
                                             tag=f"desk-close-{p.id}", duration=session)
                price_txt = f"${limit:.2f} limit ({'pre-market' if session == 'pre' else 'after-hours'})"
            else:
                order = self.md.place_equity(acct, p.ticker, "sell", p.shares or p.qty, None,
                                             tag=f"desk-close-{p.id}")
                price_txt = "market"
        else:
            legs = p.order_legs
            if not legs or not all(x.get("occ") for x in legs):
                return None
            if check.debit is None:
                return f"Wanted to close {p.label()} ({reason}) but had no live quote. Will retry next check."
            if len(legs) == 1:
                price = round_credit(check.debit, tick)
                order = self.md.place_option(acct, p.ticker, legs[0]["occ"], "sell_to_close", p.qty, price,
                                             tag=f"desk-close-{p.id}")
                price_txt = f"${price:.2f} credit"
            else:
                closing_kind = "debit" if (p.kind or "credit") == "credit" else "credit"
                price = (round_debit(check.debit, tick) if closing_kind == "debit"
                         else round_credit(check.debit, tick))
                order = self.md.place_spread(acct, p.ticker,
                                             [(x["occ"], _close_side(x), p.qty * x.get("ratio", 1)) for x in legs],
                                             p.qty, price, closing_kind, tag=f"desk-close-{p.id}")
                price_txt = f"${price:.2f} {closing_kind}"
        oid = str(order.get("id") or "")
        if not oid:
            return f"Close order for {p.label()} was not accepted: {order}"
        self.j.update_position(p.id, status="closing", close_order_id=oid, exit_reason=reason)
        self.j.event("Risk and journal", f"Paper close sent for {p.label()} ({reason}) at {price_txt}")
        return f"PAPER CLOSE #{p.id}: {p.label()} ({reason}), {price_txt}."

    # ---------- order status ----------
    def sync(self) -> list[str]:
        notes = []
        acct = self.account()
        for p in self.j.positions_with_status("pending"):
            if p.mode != "paper" or not p.open_order_id:
                continue
            o = self.md.get_order(acct, p.open_order_id)
            st = str(o.get("status", "")).lower()
            if st == "filled":
                fill = abs(float(o.get("avg_fill_price") or p.limit_price or p.credit))
                extra = {}
                if p.structure == "stock":
                    stop, target = reanchor(p.limit_price or p.credit, fill, p.stop_price, p.target_price)
                    extra = dict(stop_price=stop, target_price=target)
                    lv = levels("stock", fill, shares=p.shares or p.qty, stop_price=stop, target_price=target)
                else:
                    width = p.width
                    if not width and p.structure in ("bull_put", "bear_call", "iron_condor"):
                        width = width_of({k: v for k, v in (("short_put", p.short_put), ("long_put", p.long_put),
                                                             ("short_call", p.short_call),
                                                             ("long_call", p.long_call)) if v is not None})
                    lv = levels(p.structure, fill, qty=p.qty, width=width or 0, sleeve=p.sleeve)
                self.j.update_position(p.id, status="open", credit=fill, max_loss=lv["max_loss"],
                                       max_profit=lv["max_profit"], entry_net=lv["entry_net"],
                                       stop_at=lv["stop_at"], target_at=lv["target_at"], **extra)
                self.j.event("Risk and journal", f"Paper fill: {p.label()} at ${fill:.2f}")
                stop_note = ""
                if p.structure == "stock" and extra.get("stop_price"):
                    stop_note = " " + self._rest_stop(acct, p.id, p.ticker, p.shares or p.qty, extra["stop_price"])
                notes.append(f"PAPER FILL #{p.id}: {p.label()} at ${fill:.2f} x{p.qty}. "
                             f"Max loss ${lv['max_loss']:.0f}. Watching it now.{stop_note}")
            elif st in DONE_BAD:
                self.j.update_position(p.id, status="cancelled", exit_reason=f"entry {st}")
                self.j.event("Main agent", f"Paper order for {p.label()} {st}, slot freed")
                notes.append(f"Paper order #{p.id} for {p.label()} was {st}. Slot is free again.")
        for p in self.j.open_positions():
            if p.mode != "paper" or p.structure != "stock" or p.status != "open" or not p.stop_price:
                continue
            entry = abs(p.entry_net) if p.entry_net is not None else p.credit
            if entry and (entry - p.stop_price) / entry < MIN_STOP_PCT - 1e-9:
                stop, target = reanchor(p.limit_price or entry, entry, p.stop_price, p.target_price)
                lv = levels("stock", entry, shares=p.shares or p.qty, stop_price=stop, target_price=target)
                self.j.update_position(p.id, stop_price=stop, target_price=target, max_loss=lv["max_loss"],
                                       stop_at=lv["stop_at"], target_at=lv["target_at"])
                self.j.event("Risk and journal", f"Reset {p.label()} stop to {stop:.2f} (was too close to the fill)")
                if p.stop_order_id:
                    self._cancel_quiet(acct, p.stop_order_id)
                    self.j.update_position(p.id, stop_order_id=None)
                self._rest_stop(acct, p.id, p.ticker, p.shares or p.qty, stop)
        # Resting stops: record the ones that filled, put back any that are missing.
        for p in self.j.open_positions():
            if p.mode != "paper" or p.structure != "stock" or p.status != "open" or not p.stop_price:
                continue
            if not p.stop_order_id:
                self._rest_stop(acct, p.id, p.ticker, p.shares or p.qty, p.stop_price)
                continue
            try:
                o = self.md.get_order(acct, p.stop_order_id)
            except Exception:
                continue
            st = str(o.get("status", "")).lower()
            if st == "filled":
                fill = abs(float(o.get("avg_fill_price") or p.stop_price))
                entry = abs(p.entry_net) if p.entry_net is not None else p.credit
                realized = self.j.close_generic(p.id, (fill - entry) * (p.shares or p.qty), fill, "stop")
                self.j.event("Risk and journal", f"Resting stop filled: {p.label()} for {realized:+.0f}")
                notes.append(f"STOPPED OUT #{p.id}: {p.label()} at ${fill:.2f} by the resting stop. "
                             f"Realized ${realized:+.2f}.")
            elif st in DONE_BAD:
                self.j.update_position(p.id, stop_order_id=None)
        for p in self.j.positions_with_status("closing"):
            if p.mode != "paper" or not p.close_order_id:
                continue
            o = self.md.get_order(acct, p.close_order_id)
            st = str(o.get("status", "")).lower()
            if st == "filled":
                fill = abs(float(o.get("avg_fill_price") or 0))
                if p.structure == "stock":
                    entry = abs(p.entry_net) if p.entry_net is not None else p.credit
                    realized = (fill - entry) * (p.shares or p.qty)
                else:
                    entry_net = p.entry_net if p.entry_net is not None else p.credit
                    close_net = -fill if (p.kind or "credit") == "credit" else fill
                    realized = (entry_net + close_net) * 100 * p.qty
                realized = self.j.close_generic(p.id, realized, fill, p.exit_reason or "auto")
                self.j.event("Risk and journal", f"Paper close filled: {p.label()} for {realized:+.0f}")
                notes.append(f"PAPER CLOSED #{p.id}: {p.label()} at ${fill:.2f}. Realized ${realized:+.2f}.")
            elif st in DONE_BAD:
                self.j.update_position(p.id, status="open", close_order_id=None)
                extra = ""
                if p.structure == "stock" and p.stop_price and not p.stop_order_id:
                    extra = " " + self._rest_stop(acct, p.id, p.ticker, p.shares or p.qty, p.stop_price)
                notes.append(f"Close order for {p.label()} was {st}. I'll try again at the next check.{extra}")
        return notes
