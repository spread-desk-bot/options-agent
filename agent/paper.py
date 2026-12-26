"""Paper trading in the Tradier sandbox, for every strategy sleeve.

The bot places, tracks and closes its own orders against Tradier's virtual account.
Positions are sized as if the account were the real one (starting capital plus
deposits plus realized P&L), not the sandbox's $100,000.

Fills: the sandbox fills orders against its own 15-minute-delayed prices, so its fill prices
are not used. Every entry and exit is priced off live quotes instead (see LiveFills): an entry
fills when the live market reaches the limit, an exit fills at the live bid or ask when it's sent.
The sandbox still gets every order, as a mirror you can see in Tradier.

Safety: this module refuses to run unless TRADIER_ENV is "sandbox".
"""
from __future__ import annotations

import datetime as dt
import json
import math

from .config import ETFS
from .levels import levels

MIN_STOP_PCT = 0.04  # matches momentum.STOP_RANGE[0]



def _after_close(now) -> bool:
    """Unfilled entries are dropped at 3:59 PM ET (tests patch this, so they don't depend on the clock)."""
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo("America/New_York")).time() >= dt.time(15, 59)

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


MIN_WORKING_S = 120        # a limit at the mid counts as filled only after it has worked 2 minutes
ORB_CHASE = 0.05          # ORB entries pay up to $0.05 over the mid
ORB_ENTRY_TTL_S = 15 * 60  # an ORB entry not filled in 15 minutes is cancelled
RESTING_STOPS = False  # the sandbox would fill them on delayed prices; the 1-minute live check is the stop


class LiveFills:
    """Prices for a position from live quotes: what it costs to open it and what closing it pays."""

    def __init__(self, live):
        self.live = live

    def stock(self, ticker: str) -> dict | None:
        q = (self.live.quotes([ticker]) or {}).get(ticker) or {}
        bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
        if bid <= 0 or ask <= 0:
            return None
        return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2}

    def legs(self, ticker: str, expiration: str, legs: list[dict]) -> dict | None:
        """Per-unit prices for a set of option legs (long +, short -):
        open_pay  = what buying the position costs at the market (negative = a credit received),
        close_get = what selling it back pays at the market (negative = a debit paid), and the mid."""
        chain = self.live.chain(ticker, expiration)
        by_sym = {o.symbol: o for o in chain}
        by_strike = {(o.option_type, round(o.strike, 2)): o for o in chain}
        open_pay = close_get = mid = 0.0
        for leg in legs:
            o = by_sym.get(leg.get("occ")) or by_strike.get((leg["type"], round(float(leg["strike"]), 2)))
            if o is None or o.bid is None or o.ask is None or o.ask <= 0:
                return None
            r = leg.get("ratio", 1)
            if leg["side"] == "long":
                open_pay += r * o.ask; close_get += r * o.bid; mid += r * o.mid
            else:
                open_pay -= r * o.bid; close_get -= r * o.ask; mid -= r * o.mid
        return {"open_pay": round(open_pay, 4), "close_get": round(close_get, 4), "mid": round(mid, 4)}


def entry_fill(kind: str, limit: float, px: dict, age_s: float) -> float | None:
    """Live-quote fill for a working entry order, or None if it wouldn't have filled yet.
    Marketable (the far side reached the limit): fills at the market. At the mid: fills at the
    limit after it has worked a couple of minutes, as limit orders at the mid usually do."""
    if kind == "stock":
        if px["ask"] <= limit:
            return round(px["ask"], 2)
        return round(limit, 2) if px["mid"] <= limit and age_s >= MIN_WORKING_S else None
    if kind == "credit":
        recv_nat, recv_mid = -px["open_pay"], -px["mid"]
        if recv_nat >= limit:
            return round(recv_nat, 2)
        return round(limit, 2) if recv_mid >= limit and age_s >= MIN_WORKING_S else None
    pay_nat = px["open_pay"]
    if pay_nat <= limit:
        return round(max(pay_nat, 0.01), 2)
    return round(limit, 2) if px["mid"] <= limit and age_s >= MIN_WORKING_S else None


class Paper:
    def __init__(self, md, journal, env: str, live=None):
        if env != "sandbox":
            raise RuntimeError("Paper mode only runs against the Tradier sandbox (TRADIER_ENV=sandbox).")
        self.md = md          # the sandbox: where the mirror orders go
        self.j = journal
        self.px = LiveFills(live or md)   # where fill prices come from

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
                                      legs_json="[]", fill_model="live", ticket_id=t.get("ticket_id"))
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
        if t.get("sleeve") in ("zerodte", "orblong") and t.get("natural"):
            # Breakouts run away from a limit at the mid (Dec 18 never filled and would have won):
            # pay up to the ask, as long as it's within ORB_CHASE of the mid.
            raw = min(t["natural"], raw + ORB_CHASE)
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
        lv = levels(structure, price, qty=qty, width=width, sleeve=sleeve, ticker=t.get("ticker"))
        strikes = t.get("legs") if structure in ("bull_put", "bear_call", "iron_condor") else {}
        pid = self.j.add_position(**common, expiration=t["expiration"], credit=price, qty=qty,
                                  max_loss=lv["max_loss"], max_profit=lv["max_profit"], open_order_id=oid,
                                  limit_price=price, kind=kind, legs_json=json.dumps(legs),
                                  occ=json.dumps(t.get("occ") or {}), entry_net=lv["entry_net"],
                                  stop_at=lv["stop_at"], target_at=lv["target_at"], exit_dte=lv["exit_dte"],
                                  width=width, fill_model="live", hold_until=t.get("hold_until"),
                                  ticket_id=t.get("ticket_id"), **(strikes or {}))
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

    # The live price feed started 2026-12-15 at 1:21 PM ET. Trades opened after that were priced
    # off live quotes, so the limit the bot sent is a fair entry; the sandbox's fill isn't.
    LIVE_FEED_SINCE = "2026-12-15T18:21:00+00:00"

    def _reprice_legacy(self) -> None:
        for p in ([] if self.j.get("repriced_v1") else self.j.open_positions()):
            if p.fill_model or not p.limit_price or p.opened_at < self.LIVE_FEED_SINCE or p.mode != "paper":
                continue
            fill = p.limit_price
            extra = {}
            if p.structure == "stock":
                stop, target = reanchor(fill, fill, p.stop_price, p.target_price)
                extra = dict(stop_price=stop, target_price=target)
                lv = levels("stock", fill, shares=p.shares or p.qty, stop_price=stop, target_price=target)
            else:
                lv = levels(p.structure, fill, qty=p.qty, width=p.width or 0, sleeve=p.sleeve, ticker=p.ticker)
            self.j.update_position(p.id, credit=fill, max_loss=lv["max_loss"], max_profit=lv["max_profit"],
                                   entry_net=lv["entry_net"], stop_at=lv["stop_at"], target_at=lv["target_at"],
                                   fill_model="repriced", **extra)
            self.j.event("Risk and journal", f"Re-priced {p.label()} to its live-price entry ${fill:.2f} "
                                             f"(the sandbox had filled it on delayed prices)")
        self.j.set("repriced_v1", "1")
        if not self.j.get("repriced_v2"):
            # Stocks re-priced to their live entry get their original planned stop and target back
            # (the old fill had shifted them).
            for p in self.j.open_positions():
                if p.structure != "stock" or p.fill_model != "repriced":
                    continue
                row = self.j.db.execute("SELECT data FROM tickets WHERE ticker=? AND created_at<=? "
                                        "ORDER BY id DESC LIMIT 1", (p.ticker, p.opened_at)).fetchone()
                t = json.loads(row["data"] or "{}") if row else {}
                if t.get("stop_price") and t.get("target_price") and abs((t.get("price") or 0) - p.credit) < 0.011:
                    lv = levels("stock", p.credit, shares=p.shares or p.qty, stop_price=t["stop_price"],
                                target_price=t["target_price"])
                    self.j.update_position(p.id, stop_price=t["stop_price"], target_price=t["target_price"],
                                           max_loss=lv["max_loss"], stop_at=lv["stop_at"], target_at=lv["target_at"])
                    self.j.event("Risk and journal", f"{p.label()}: back to its planned stop {t['stop_price']:.2f} "
                                                     f"and target {t['target_price']:.2f}")
            self.j.set("repriced_v2", "1")

    # ---------- exits ----------
    def _close_price(self, p, session: str | None, limit: float | None) -> tuple[float, float] | None:
        """(price per unit as quoted, realized $) for closing now at live prices, or None without a quote."""
        if p.structure == "stock":
            q = self.px.stock(p.ticker)
            if not q:
                return None
            fill = q["bid"]
            if session and limit and fill < limit:
                return (None, None)  # the bid is under the extended-hours limit: it wouldn't fill
            entry = abs(p.entry_net) if p.entry_net is not None else p.credit
            return round(fill, 4), round((fill - entry) * (p.shares or p.qty), 2)
        px = self.px.legs(p.ticker, p.expiration, p.order_legs)
        if not px:
            return None
        entry_net = p.entry_net if p.entry_net is not None else p.credit
        realized = (entry_net + px["close_get"]) * 100 * p.qty
        return round(abs(px["close_get"]), 4), round(realized, 2)

    def exit(self, check, reason: str, session: str | None = None, limit: float | None = None) -> str | None:
        """Close at live prices (the bid or ask you'd actually get right now). The same close also goes
        to the sandbox as a mirror. session "pre"/"post" (stocks only) sends the mirror as an
        extended-hours limit order."""
        p = check.position
        if p.status != "open" or p.mode != "paper":
            return None
        priced = self._close_price(p, session, limit)
        if priced is None:
            return f"Wanted to close {p.label()} ({reason}) but had no live quote. Will retry next check."
        if priced == (None, None):
            return f"{p.label()}: the bid is under the ${limit:.2f} limit, so the sell wouldn't fill yet. Checking again soon."
        fill, realized = priced
        acct = self.account()
        tick = tick_for(p.ticker)
        try:  # mirror in the sandbox; its own fill price is not used
            if p.structure == "stock":
                if p.stop_order_id:
                    self._cancel_quiet(acct, p.stop_order_id)
                if session and limit:
                    self.md.place_equity(acct, p.ticker, "sell", p.shares or p.qty, round(limit, 2),
                                         tag=f"desk-close-{p.id}", duration=session)
                else:
                    self.md.place_equity(acct, p.ticker, "sell", p.shares or p.qty, None, tag=f"desk-close-{p.id}")
            elif p.order_legs and all(x.get("occ") for x in p.order_legs):
                legs = p.order_legs
                if len(legs) == 1:
                    self.md.place_option(acct, p.ticker, legs[0]["occ"], "sell_to_close", p.qty,
                                         round_credit(fill, tick), tag=f"desk-close-{p.id}")
                else:
                    closing_kind = "debit" if (p.kind or "credit") == "credit" else "credit"
                    price = round_debit(fill, tick) if closing_kind == "debit" else round_credit(fill, tick)
                    self.md.place_spread(acct, p.ticker,
                                         [(x["occ"], _close_side(x), p.qty * x.get("ratio", 1)) for x in legs],
                                         p.qty, price, closing_kind, tag=f"desk-close-{p.id}")
        except Exception as e:
            print(f"Sandbox mirror close for #{p.id} not accepted: {e}")
        self.j.update_position(p.id, stop_order_id=None)
        realized = self.j.close_generic(p.id, realized, fill, reason)
        what = ("sold at the bid" if p.structure == "stock" else
                "bought back at the ask" if (p.kind or "credit") == "credit" else "sold at the bid")
        self.j.event("Risk and journal", f"Paper close ({reason}): {p.label()} {what} ${fill:.2f}, {realized:+.0f}")
        when = {"pre": " pre-market", "post": " after hours"}.get(session or "", "")
        return (f"PAPER CLOSED #{p.id}: {p.label()} ({reason}){when}, {what} ${fill:.2f} on live prices. "
                f"Realized ${realized:+.2f}.")

    def partial_exit(self, p, qty: int, stage: int, fields: dict) -> str | None:
        """Sell part of a position at live prices (the bid, or the market price of the spread)."""
        if p.mode != "paper" or qty <= 0:
            return None
        if p.structure == "stock":
            q = self.px.stock(p.ticker)
            if not q:
                return None
            entry = abs(p.entry_net) if p.entry_net is not None else p.credit
            fill, realized = q["bid"], (q["bid"] - entry) * qty
        else:
            px = self.px.legs(p.ticker, p.expiration, p.order_legs)
            if not px:
                return None
            entry_net = p.entry_net if p.entry_net is not None else p.credit
            fill, realized = abs(px["close_get"]), (entry_net + px["close_get"]) * 100 * qty
        acct = self.account()
        try:  # mirror
            if p.structure == "stock":
                self.md.place_equity(acct, p.ticker, "sell", qty, None, tag=f"desk-tp{stage}-{p.id}")
            elif p.order_legs and all(x.get("occ") for x in p.order_legs):
                legs = p.order_legs
                if len(legs) == 1:
                    self.md.place_option(acct, p.ticker, legs[0]["occ"], "sell_to_close", qty,
                                         round_credit(fill, tick_for(p.ticker)), tag=f"desk-tp{stage}-{p.id}")
                else:
                    kind = "debit" if (p.kind or "credit") == "credit" else "credit"
                    price = round_debit(fill, tick_for(p.ticker)) if kind == "debit" else \
                        round_credit(fill, tick_for(p.ticker))
                    self.md.place_spread(acct, p.ticker, [(x["occ"], _close_side(x), qty * x.get("ratio", 1))
                                                         for x in legs], qty, price, kind, tag=f"desk-tp{stage}-{p.id}")
        except Exception as e:
            print(f"Sandbox mirror for TP{stage} on #{p.id} not accepted: {e}")
        realized = self.j.partial_close(p.id, qty, realized, fields)
        self.j.event("Risk and journal", f"TP{stage}: sold {qty} of {p.label()} at ${fill:.2f}, {realized:+.2f}")
        return f"TP{stage} #{p.id}: sold {qty} of {p.label()} at ${fill:.2f} on live prices, banked ${realized:+.2f}."

    # ---------- order status ----------
    def sync(self) -> list[str]:
        """Working entries fill when the LIVE market reaches them (see entry_fill); the sandbox's own
        fills are ignored. Day orders still working at the close are cancelled."""
        notes = []
        acct = self.account()
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        now = dt.datetime.now(dt.timezone.utc)
        et_today = now.astimezone(et).date()
        late = _after_close(now)
        self._reprice_legacy()
        for p in self.j.positions_with_status("pending"):
            if p.mode != "paper":
                continue
            opened = dt.datetime.fromisoformat(p.opened_at)
            # A rejected mirror order means the order itself was bad (symbol, size): drop it.
            st = ""
            if p.open_order_id:
                try:
                    st = str(self.md.get_order(acct, p.open_order_id).get("status", "")).lower()
                except Exception:
                    st = ""
            stale = p.sleeve in ("zerodte", "orblong") and (now - opened).total_seconds() >= ORB_ENTRY_TTL_S
            if st in ("rejected", "error") or opened.astimezone(et).date() < et_today or late or stale:
                why = (f"entry {st}" if st in ("rejected", "error") else
                       "entry not filled in 15 minutes" if stale and not late else "entry expired unfilled")
                if p.open_order_id and st not in DONE_BAD:
                    self._cancel_quiet(acct, p.open_order_id)
                self.j.update_position(p.id, status="cancelled", exit_reason=why)
                self.j.event("Main agent", f"Paper order for {p.label()} {why.replace('entry ', '')}, slot freed")
                notes.append(f"Paper order #{p.id} for {p.label()}: {why.replace('entry ', '')}. Slot is free again.")
                continue
            kind = p.kind or "credit"
            try:
                px = self.px.stock(p.ticker) if p.structure == "stock" else \
                    self.px.legs(p.ticker, p.expiration, p.order_legs)
            except Exception as e:
                print(f"No live quote for #{p.id}: {e}")
                px = None
            if not px:
                continue
            fill = entry_fill("stock" if p.structure == "stock" else kind, p.limit_price or p.credit, px,
                              (now - opened).total_seconds())
            if fill is None:
                continue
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
                lv = levels(p.structure, fill, qty=p.qty, width=width or 0, sleeve=p.sleeve, ticker=p.ticker)
            self.j.update_position(p.id, status="open", credit=fill, max_loss=lv["max_loss"],
                                   max_profit=lv["max_profit"], entry_net=lv["entry_net"],
                                   stop_at=lv["stop_at"], target_at=lv["target_at"], fill_model="live", **extra)
            how = "at the market" if fill != round(p.limit_price or 0, 2) else "at the limit"
            self.j.event("Risk and journal", f"Paper fill (live prices): {p.label()} at ${fill:.2f} {how}")
            notes.append(f"PAPER FILL #{p.id}: {p.label()} at ${fill:.2f} x{p.qty} ({how}, on live prices). "
                         f"Max loss ${lv['max_loss']:.0f}. Watching it every minute.")
        self._check_stock_stops(acct)
        notes += self._settle_legacy(acct)
        return notes

    def _check_stock_stops(self, acct) -> None:
        for p in self.j.open_positions():
            if p.mode != "paper" or p.structure != "stock" or p.status != "open":
                continue
            if p.stop_order_id and not RESTING_STOPS:
                # Resting sandbox stops would fire on delayed prices; the live 1-minute check is the stop.
                self._cancel_quiet(acct, p.stop_order_id)
                self.j.update_position(p.id, stop_order_id=None)
            if not p.stop_price:
                continue
            entry = abs(p.entry_net) if p.entry_net is not None else p.credit
            if (p.tp_stage or 0) > 0:
                # The take-profit ladder moved this stop up on purpose: never pull it back down,
                # and repair any position an older run already reset.
                from . import ladder
                floor = round(entry * (1 + ladder.STOCK_STEP * (p.tp_stage - 1)), 2)
                cap = round(entry * (1 + ladder.STOCK_CAP), 2)
                fix = {}
                if p.stop_price < floor - 1e-9:
                    fix["stop_price"] = floor
                if (p.target_price or 0) < cap - 1e-9:
                    fix["target_price"] = cap
                if fix:
                    self.j.update_position(p.id, **fix)
                    self.j.event("Risk and journal", f"Restored {p.label()} ladder stop {fix.get('stop_price', p.stop_price):.2f}")
                continue
            if p.sleeve == "momentum" and entry and (entry - p.stop_price) / entry < MIN_STOP_PCT - 1e-9:
                stop, target = reanchor(p.limit_price or entry, entry, p.stop_price, p.target_price)
                lv = levels("stock", entry, shares=p.shares or p.qty, stop_price=stop, target_price=target)
                self.j.update_position(p.id, stop_price=stop, target_price=target, max_loss=lv["max_loss"],
                                       stop_at=lv["stop_at"], target_at=lv["target_at"])
                self.j.event("Risk and journal", f"Reset {p.label()} stop to {stop:.2f} (was too close to the fill)")

    def _settle_legacy(self, acct) -> list[str]:
        """Closes sent before live-price fills: settle them at the price the bot asked for."""
        notes = []
        for p in self.j.positions_with_status("closing"):
            if p.mode != "paper" or not p.close_order_id:
                continue
            try:
                o = self.md.get_order(acct, p.close_order_id)
            except Exception:
                continue
            fill = abs(float(o.get("price") or 0)) or abs(float(o.get("avg_fill_price") or 0))
            if not fill:
                continue
            if p.structure == "stock":
                entry = abs(p.entry_net) if p.entry_net is not None else p.credit
                realized = (fill - entry) * (p.shares or p.qty)
            else:
                entry_net = p.entry_net if p.entry_net is not None else p.credit
                close_net = -fill if (p.kind or "credit") == "credit" else fill
                realized = (entry_net + close_net) * 100 * p.qty
            realized = self.j.close_generic(p.id, realized, fill, p.exit_reason or "auto")
            self.j.event("Risk and journal", f"Paper close settled: {p.label()} at ${fill:.2f}, {realized:+.0f}")
            notes.append(f"PAPER CLOSED #{p.id}: {p.label()} at ${fill:.2f}. Realized ${realized:+.2f}.")
        return notes
