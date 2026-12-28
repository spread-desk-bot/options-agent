"""Main agent: runs the schedule, calls the subagents, applies the gate and reports.

Usage:
  python -m agent run premarket|lunch|close   (scheduled runs; add --force to ignore the time window)
  python -m agent messages                     (handle Telegram replies only)
  python -m agent chat-id                      (print chat ids that messaged the bot, for setup)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import re
import time
from zoneinfo import ZoneInfo

from . import ladder, session, analyst, momentum, risk, scanner, strats, writer
from .levels import credit_stop
from .config import (ACTIVE_SLEEVES, DAY_STOP_PCT, MAX_SAMEDAY_OPEN, SAME_DIR_RISK_PCT, SAMEDAY_SLEEVES,
                     SIGNAL_RISK_PCT)
from .config import DB_PATH, ETFS, RULES, SLEEVES, STATE_PATH, TOTAL_RISK_PCT, WATCHLIST, secrets
from .journal import Journal
from .paper import Paper
from .telegram import HELP, Telegram, parse
from .tradier import Tradier

ET = ZoneInfo("America/New_York")
SLEEVE_ORDER = ["zerodte", "orblong", "lev3x", "swing", "credit", "debit", "options", "momentum"]
NO_LADDER = {"zerodte", "orblong", "lev3x", "swing"}   # backtested with fixed exits; the ladder made these worse
STATUS_ORDER = {"proposed": 0, "queued": 1, "blocked": 2}


def _clean(x):
    """Replace NaN and infinity with None so the website can always read the file."""
    import math
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return x


def ticket_score(t: dict) -> float:
    sleeve = t.get("sleeve", "credit")
    if sleeve == "credit":
        return t["price"] / t["width"] if t.get("width") else 0
    if sleeve == "debit":
        return (t.get("max_profit") or 0) / max(t["max_loss"], 1)
    return t.get("rel_volume") or 0
SLOTS = {"premarket": (8, 45), "lunch": (12, 15), "close": (16, 30)}
# Live scans run on every trigger in market hours, skipping the first and last
# 15 minutes when spreads are widest.
LIVE_START, LIVE_END = (9, 45), (15, 45)
WINDOW_BEFORE_MIN, WINDOW_AFTER_MIN = 20, 90  # GitHub's scheduler can run late


def now_et() -> dt.datetime:
    return dt.datetime.now(ET)


# GitHub's scheduler often runs late (sometimes hours) or skips a time, so a
# slot stays due from 20 minutes before its time until the next slot starts.
# Every scheduled run checks for a due slot, so any late run catches up.
SLOT_ENDS = {"premarket": (12, 15), "lunch": (16, 0), "close": (23, 59)}


def _at(now: dt.datetime, hm) -> dt.datetime:
    return now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


def in_window(slot: str, now: dt.datetime) -> bool:
    start = _at(now, SLOTS[slot]) - dt.timedelta(minutes=WINDOW_BEFORE_MIN)
    return start <= now < _at(now, SLOT_ENDS[slot])


# A full scan (every ticker, chains, the 4,900-stock sweep) every 5 minutes; the 1-minute runs in
# between only check open positions, the momentum watchlist and 0DTE.
FULL_SCAN_EVERY_S = 270

# Tradier's extended sessions for stocks (limit orders only). Options don't trade then.
PRE_SESSION, POST_SESSION = ((7, 0), (9, 24)), ((16, 0), (19, 55))


def extended_session(now: dt.datetime) -> str | None:
    t = (now.hour, now.minute)
    if PRE_SESSION[0] <= t < PRE_SESSION[1]:
        return "pre"
    if POST_SESSION[0] <= t < POST_SESSION[1]:
        return "post"
    return None


def in_live_window(now: dt.datetime) -> bool:
    from . import session
    return _at(now, LIVE_START) <= now < _at(now, session.at(*LIVE_END))


def ticket_key(t: dict) -> str:
    legs = "|".join(str(l.get("occ") or l.get("strike")) for l in (t.get("order_legs") or []))
    return f"{t['ticker']}:{t['structure']}:{t.get('expiration') or ''}:{legs}"


def due_slot(now: dt.datetime):
    """The slot whose window we're in right now, if any (later slots win)."""
    for slot in reversed(list(SLOTS)):
        if in_window(slot, now):
            return slot
    return None


class Desk:
    def __init__(self):
        self.sec = secrets()
        self.j = Journal()
        self._changes0 = self.j.db.total_changes
        self.tg = Telegram(self.sec.telegram_bot_token, self.sec.telegram_chat_id)
        # broker: the account orders go to (the sandbox in paper mode).
        # md: where prices come from. With a live-data token that's the real-time brokerage feed,
        # opened data-only so it can never touch an account.
        self.broker = Tradier(self.sec.tradier_token, self.sec.tradier_env) if self.sec.tradier_token else None
        self.md = self.broker
        self.data_problem = ""
        if self.sec.tradier_data_token:
            live = Tradier(self.sec.tradier_data_token, "production", data_only=True)
            err = None
            for attempt in range(3):   # a network blip shouldn't drop the run onto delayed prices
                try:
                    live._get("/markets/quotes", symbols="SPY")  # check Tradier accepts the token for data
                    self.md, err = live, None
                    break
                except Exception as e:
                    err = e
                    time.sleep(2 * (attempt + 1))
            if err is not None:
                # Positions are still watched on the delayed sandbox feed, but no new trade opens on it.
                self.data_problem = f"Live price feed unavailable, using delayed prices: {str(err)[:160]}"
                print(self.data_problem)
        if self.md and self.sec.finnhub_key:
            from .earnings import Earnings
            self.md.earnings_source = Earnings(self.sec.finnhub_key)
        # alerts: recommend only. paper: the bot trades the Tradier sandbox itself.
        self.mode = os.environ.get("TRADING_MODE", "alerts").strip().lower() or "alerts"
        if self.mode == "live":
            raise RuntimeError("Live auto trading is not enabled in this version.")
        self.paper = Paper(self.broker, self.j, self.sec.tradier_env, live=self.md) \
            if (self.mode == "paper" and self.broker) else None
        self.last_scan = {}

    # ---------- helpers ----------
    def _set_session(self, day: dt.date) -> None:
        """Today's close from Tradier's calendar (cached for the day), so half days end early."""
        key = f"close_time:{day.isoformat()}"
        hm = self.j.get(key)
        if hm is None:
            try:
                hm = self.md.session_close(day) or "16:00"
                self.j.set(key, hm)
            except Exception:
                hm = "16:00"
        session.set_close(hm)

    def trading_day(self, day: dt.date) -> bool:
        if self.md:
            try:
                return self.md.is_trading_day(day)
            except Exception:
                pass
        return day.weekday() < 5

    def price(self, ticker: str) -> float | None:
        try:
            q = self.md.quotes([ticker]).get(ticker) or {}
            return float(q.get("last") or q.get("close") or 0) or None
        except Exception:
            return None

    def earnings(self, ticker: str) -> str | None:
        if ticker in ETFS:
            return "none"
        try:
            d = self.md.next_earnings(ticker)
            return d.isoformat() if d else None
        except Exception:
            return None

    # ---------- risk and journal subagent ----------
    def monitor(self, act: bool = False) -> tuple[list, list[str], float]:
        """Check every open spread. With act=True in paper mode, exits are placed automatically."""
        checks, alerts, open_pnl = [], [], 0.0
        for p in self.j.open_positions():
            if p.status == "pending":
                continue
            chain = []
            if self.md and p.structure != "stock":
                try:
                    chain = self.md.chain(p.ticker, p.expiration)
                except Exception:
                    chain = []
            px = self.price(p.ticker) if self.md else None
            earn = self.earnings(p.ticker) if self.md else None
            c = risk.check_position(p, px, chain, earn)
            n_ = now_et()
            if str(p.id) in (self.j.get("close_now") or "").split(","):
                c.alerts.append(("manual", f"{p.label()}: closing it now, as asked."))
            if ((p.sleeve or "credit") not in ACTIVE_SLEEVES and p.status == "open" and n_.weekday() < 5
                    and (9, 31) <= (n_.hour, n_.minute) < session.at(16, 0)):
                # Paused strategy: nothing left to learn from it, so close it and free the capital.
                c.alerts.append(("paused", f"{p.label()}: its strategy is paused, closing it."))
            if p.status == "open" and c.pnl is not None:
                p, c, notes = self._ladder(p, c, chain, px, earn, act)
                alerts += notes
            checks.append(c)
            open_pnl += c.pnl or 0
            for kind, text in c.alerts:
                if self.j.alert_once(f"{p.id}:{kind}:{dt.date.today().isoformat()}"):
                    alerts.append(text)
                    self.j.event("Risk and journal", text)
            exit_kinds = [k for k, _ in c.alerts if k in ("stop", "target", "dte", "breach", "earnings", "time",
                                                          "paused", "manual")]
            if act and self.paper and exit_kinds and p.status == "open":
                try:
                    note = self.paper.exit(c, exit_kinds[0])
                    if note:
                        alerts.append(note)
                except Exception as e:
                    alerts.append(f"Couldn't send the paper close for {p.label()}: {e}")
        equity = self.j.book_equity() + open_pnl
        if equity < RULES.drawdown_alert_level and self.j.alert_once(f"drawdown:{dt.date.today().isoformat()}"):
            alerts.append(f"Account is at ${equity:.0f}, under the ${RULES.drawdown_alert_level:.0f} line. "
                          "Trading continues at normal size, per your rule.")
        self.open_pnl_now = round(open_pnl, 2)
        return checks, alerts, round(open_pnl, 2)

    def _ladder(self, p, c, chain, px, earn, act):
        """Scaled exits (ladder.py): bank part of the position at each stage and move the stop up."""
        notes = []
        if (p.sleeve or "credit") == "zerodte":
            upd, sells, stage_notes = ladder.orb_step(p, c.pnl)
        elif (p.sleeve or "credit") == "orblong":
            upd, sells, stage_notes = ladder.orb_long_step(p, c.pnl)
        elif (p.sleeve or "credit") in NO_LADDER:
            return p, c, notes
        else:
            first = ladder.init(p)
            if first:
                self.j.update_position(p.id, **first)
                p = self.j.position(p.id)
            price = c.price if p.structure == "stock" else None
            upd, sells, stage_notes = ladder.step(p, price, c.pnl)
        if not upd and not sells:
            return p, c, notes
        if sells and act and self.paper and p.mode == "paper":
            fields = {k: v for k, v in upd.items() if k not in ("qty", "shares")}
            first_sell = True
            for s in sells:
                note = self.paper.partial_exit(p, s.qty, s.stage, fields if first_sell else {})
                first_sell = False
                if note:
                    notes.append(note)
                p = self.j.position(p.id)
            rest = {k: v for k, v in upd.items() if k not in fields}
            if rest:
                self.j.update_position(p.id, **rest)
        else:
            self.j.update_position(p.id, **upd)
            if sells and p.mode != "paper":
                for s in sells:
                    notes.append(f"TP{s.stage} on {p.label()}: sell {s.qty} now "
                                 f"({int(ladder.SELL[s.stage - 1] * 100)}% of the original).")
        for n in stage_notes:
            if self.j.alert_once(f"{p.id}:{n[:4]}:ladder"):
                self.j.event("Risk and journal", n)
                if not sells or p.mode != "paper":
                    notes.append(n)
        p = self.j.position(p.id)
        if p.status != "open":
            return p, c, notes
        return p, risk.check_position(p, px, chain, earn), notes

    def positions_text(self, checks) -> str:
        lines = []
        for c in checks:
            p = c.position
            pnl = "n/a" if c.pnl is None else ("+" if c.pnl >= 0 else "-") + f"${abs(c.pnl):.0f}"
            dist = "n/a" if c.distance_pct is None else f"{c.distance_pct}%"
            tag = "" if p.status == "open" else f" [{p.status}]"
            lines.append(f"#{p.id} {p.label()}{tag} · exp {p.expiration} ({p.dte} DTE) · P&L {pnl} · "
                         f"{dist} to short strike")
        for p in self.j.positions_with_status("pending"):
            lines.append(f"#{p.id} {p.label()} [entry order working at ${p.limit_price or p.credit:.2f}]")
        return "\n".join(lines) if lines else "No open positions."

    # ---------- scanner + analyst + gate ----------
    def build_tickets(self, candidates, extra: list | None = None,
                      record: bool = True) -> list[tuple[dict, list, str]]:
        """Every strategy looks at every candidate; the gate then decides."""
        equity = self.j.book_equity()
        opens = self.j.open_positions()
        built = []
        for c in candidates:
            c.sleeve_notes = {}
            if c.status == "blocked":
                continue
            if True:
                # The scanner's general credit spreads showed no edge; only the QQQ/IWM bear call setup trades.
                c.sleeve_notes["credit"] = "Only the QQQ/IWM bear call setup trades credit spreads now"
            elif c.status == "ready":
                t, why = analyst.build_ticket(c, risk.trade_cap(equity, "credit"))
                if t:
                    built.append(t)
                else:
                    c.status, c.note = "watch", why
                c.sleeve_notes["credit"] = "Ticket built" if t else why
            else:
                c.sleeve_notes["credit"] = c.note
            for key, sleeve, fn in (("debit", "debit", strats.build_debit),
                                    ("butterfly", "debit", strats.build_butterfly),
                                    ("options", "options", strats.build_long_option)):
                if sleeve not in ACTIVE_SLEEVES:
                    c.sleeve_notes[key] = "Paused (no edge in the backtest)"
                    continue
                t, why = fn(c, risk.trade_cap(equity, sleeve))
                c.sleeve_notes[key] = "Ticket built" if t else why
                if t:
                    built.append(t)
        built += extra or []
        out = []
        for t in built:
            checks = risk.gate(t, opens, equity)
            status = ("proposed" if risk.gate_passed(checks) else
                      "queued" if risk.only_slot_failed(checks) else "blocked")
            t["score"] = round(ticket_score(t), 3)
            if record:
                t["id"] = self.j.add_ticket(t, status, checks)
            out.append((t, checks, status))
        out.sort(key=lambda x: (SLEEVE_ORDER.index(x[0].get("sleeve", "credit")), STATUS_ORDER[x[2]], -x[0]["score"]))
        return out

    # ---------- paper trading ----------
    def paper_sync(self) -> list[str]:
        if not self.paper:
            return []
        try:
            return self.paper.sync()
        except Exception as e:
            return [f"Couldn't check paper orders: {e}"]

    def _rebuild(self, old: dict, equity: float) -> tuple[dict | None, str]:
        """Re-price a ticket with fresh data using the same strategy that built it."""
        sleeve, st = old.get("sleeve", "credit"), old["structure"]
        if sleeve == "momentum":
            return momentum.revalidate(self.md, old, equity)
        if sleeve in ("zerodte", "orblong", "lev3x", "swing"):
            return None, "Intraday setups are only taken when they trigger"
        c = scanner.scan_ticker(self.md, self.j, old["ticker"])
        if c.status == "blocked":
            return None, c.note
        cap = risk.trade_cap(equity, sleeve)
        if sleeve == "credit":
            t, why = analyst.build_ticket(c, cap)
        elif st in ("bull_call", "bear_put"):
            t, why = strats.build_debit(c, cap)
        elif st == "butterfly":
            t, why = strats.build_butterfly(c, cap)
        else:
            t, why = strats.build_long_option(c, cap)
        if t and t["structure"] != st:
            return None, f"Setup changed to {t['structure'].replace('_', ' ')}"
        return t, why

    def paper_entries(self) -> list[str]:
        """Re-price last night's proposed tickets with fresh data and place the ones that still pass."""
        if not self.paper:
            return []
        notes = []
        olds = self.j.recent_tickets(hours=24, statuses=("proposed",))
        olds.sort(key=lambda t: (SLEEVE_ORDER.index(t.get("sleeve", "credit")), -(t.get("score") or 0)))
        for old in olds:
            sleeve = old.get("sleeve", "credit")
            opens = self.j.open_positions()
            used = sum(1 for p in opens if (p.sleeve or "credit") == sleeve)
            if used >= SLEEVES[sleeve]["max_positions"]:
                self.j.set_ticket_status(old["id"], "skipped")
                continue
            try:
                equity = self.j.book_equity()
                t, why = self._rebuild(old, equity)
                if not t:
                    self.j.set_ticket_status(old["id"], "expired")
                    notes.append(f"{old['ticker']} ({SLEEVES[sleeve]['label'].lower()}): no longer qualifies ({why}).")
                    continue
                checks = risk.gate(t, opens, equity)
                if not risk.gate_passed(checks):
                    failed = "; ".join(g["detail"] for g in checks if not g["passed"])
                    self.j.set_ticket_status(old["id"], "blocked")
                    notes.append(f"{old['ticker']}: blocked at entry ({failed}).")
                    continue
                t["ticket_id"] = old["id"]
                notes.append(self.paper.enter(t))
                self.j.set_ticket_status(old["id"], "placed")
            except Exception as e:
                notes.append(f"{old['ticker']}: couldn't place the paper order ({e}).")
        return notes

    def intraday(self) -> None:
        """Runs with each reply check: fills, stops and targets act within about 30 minutes."""
        if not (self.md and self.md.market_open()):
            return
        notes = self.paper_sync()
        checks, alerts, open_pnl = self.monitor(act=True)
        out = notes + alerts
        if out:
            self.notify("\n".join(out))
        self.write_state(checks, [], [], slot="check")

    # ---------- Telegram replies ----------
    def notify(self, text: str) -> None:
        """Send to Telegram. If Telegram can't be reached, keep the message and send it next run,
        so an alert is late at worst, never lost, and a network blip never stops the bot."""
        pending = json.loads(self.j.get("tg_outbox") or "[]")
        if not getattr(self, "_outbox_tried", False) and pending:
            self._outbox_tried = True
            text = "\n\n".join(["(Delayed, Telegram was unreachable)"] + pending + [text])
            pending = []
        stamp = now_et().isoformat(timespec="seconds")
        try:
            receipt = self.tg.send(text) or {}
            self.j.set("tg_outbox", "[]")
        except Exception as e:
            print(f"Telegram unreachable, message kept for the next run: {e}")
            self.j.set("tg_outbox", json.dumps((pending + [text])[-20:]))
            receipt = {"status": "failed", "error": re.sub(r"bot[0-9]+:[\w-]+", "bot***", str(e))[:200]}
        receipt["at"] = stamp
        print(f"Telegram receipt: {receipt}")
        self.j.set("tg_last", json.dumps(receipt))

    def handle_messages(self) -> None:
        if not self.tg.enabled:
            return
        pending = json.loads(self.j.get("tg_outbox") or "[]")
        if pending:
            self.notify("Catching up.")
        offset = self.j.get("tg_offset")
        try:
            texts, nxt = self.tg.my_messages(int(offset) if offset else None)
        except Exception as e:
            print(f"Couldn't read Telegram this run, will try again next minute: {e}")
            return
        if nxt is not None:
            self.j.set("tg_offset", str(nxt))
        for text in texts:
            try:
                self.notify(self.respond(parse(text)))
            except Exception as e:
                self.notify(f"Couldn't handle \"{text}\": {e}")

    def respond(self, cmd: dict) -> str:
        k = cmd["cmd"]
        if k == "help":
            return HELP
        if k == "status":
            checks, _, open_pnl = self.monitor()
            eq = self.j.book_equity()
            at_risk = sum(p.max_loss for p in self.j.open_positions())
            return (f"Equity ${eq + open_pnl:.0f} (realized base ${eq:.0f}, open {open_pnl:+.0f})\n"
                    f"At risk ${at_risk:.0f} ({100 * at_risk / max(eq, 1):.0f}% of account)\n\n"
                    + self.positions_text(checks))
        if k == "fill":
            exp = cmd["expiration"]
            if not exp:
                t = self.j.latest_ticket(cmd["ticker"])
                if t and all(abs(t["legs"].get(key, -1) - v) < 1e-6 for key, v in cmd["legs"].items()):
                    exp = t["expiration"]
            if not exp:
                return ("I couldn't match that to a ticket. Resend with the expiration at the end, "
                        "for example: filled IWM 213/212 put 0.32 2027-01-08")
            width = cmd["width"]
            max_loss = round((width - cmd["credit"]) * 100 * cmd["qty"], 2)
            sector = WATCHLIST.get(cmd["ticker"], "other")
            pid = self.j.add_position(ticker=cmd["ticker"], structure=cmd["structure"], direction=cmd["direction"],
                                      sector=sector, expiration=exp, credit=cmd["credit"], qty=cmd["qty"],
                                      max_loss=max_loss, stop_at=credit_stop(cmd["credit"], max_loss, cmd["qty"]),
                                      **cmd["legs"])
            stop = -credit_stop(cmd["credit"], max_loss, cmd["qty"])
            target = RULES.profit_target_pct_of_credit * cmd["credit"] * 100 * cmd["qty"]
            return (f"Logged #{pid}: {cmd['ticker']} {cmd['structure'].replace('_', ' ')} exp {exp}, "
                    f"credit ${cmd['credit']:.2f} x{cmd['qty']}, max loss ${max_loss:.0f}.\n"
                    f"Stop at -${stop:.0f}, target +${target:.0f}. I'll watch it from here.")
        if k == "close":
            opens = self.j.open_positions()
            match = [p for p in opens if (cmd["id"] and p.id == cmd["id"]) or
                     (cmd["ticker"] and p.ticker == cmd["ticker"])]
            if not match:
                return "No open position matches that. Send status to see the ids."
            if len(match) > 1:
                return "More than one match. Use the id instead, for example: closed 3 0.16"
            realized = self.j.close_position(match[0].id, cmd["debit"])
            return f"Closed {match[0].label()} at ${cmd['debit']:.2f}. Realized ${realized:+.2f}."
        if k == "deposit":
            self.j.add_cashflow(cmd["amount"], "deposit")
            return f"Added ${cmd['amount']:.0f}. Book equity is now ${self.j.book_equity():.0f}."
        if k == "ticker":
            if not self.md:
                return "Market data isn't connected yet (waiting on the Tradier token)."
            c = scanner.scan_ticker(self.md, self.j, cmd["ticker"])
            msg = (f"{c.ticker} ${c.price:.2f} · {c.bias} · IV rank "
                   f"{'n/a' if c.iv_rank is None else f'{c.iv_rank:.0f}'} ({c.iv_rank_source}) · "
                   f"exp move {'n/a' if c.em_pct is None else f'±{c.em_pct}%'}\n"
                   f"Support {c.support or 'n/a'} · resistance {c.resistance or 'n/a'}\n"
                   f"Scanner: {c.status}, {c.note}")
            if c.status == "ready":
                t, why = analyst.build_ticket(c, risk.trade_cap(self.j.book_equity()))
                msg += "\n\n" + (analyst.ticket_text(t) if t else f"No ticket: {why}")
            return msg
        return "I didn't understand that. Send help for the list of commands."

    # ---------- scheduled runs ----------
    def auto(self) -> None:
        """What every scheduled trigger runs: a due slot if one hasn't run today, else the 30-minute check."""
        now = now_et()
        self._set_session(now.date())
        self.j.set("pause_new:2026-12-24", "Malook: enough for today, no new trades into the half-day close")
        if not self.j.get("ask:closeall_1224"):
            # Malook asked at 11:13 AM on Dec 24 (half day) to close everything before the early close.
            ids = [str(p.id) for p in self.j.open_positions() if p.status in ("open", "pending")]
            self.j.set("close_now", ",".join(ids))
            self.j.set("ask:closeall_1224", now.isoformat())
        if not self.j.get("ask:close13_1223"):
            # Malook asked to close the SPY 732/733 spread at 3:15 PM on Dec 23 rather than wait for 3:30.
            self.j.set("close_now", "13")
            self.j.set("ask:close13_1223", now.isoformat())
        if not self.j.get("fix:bear_retry_1217"):
            # Today's IWM bear call failed on a leg-name bug; let it be tried again.
            self.j.db.execute("DELETE FROM kv WHERE key LIKE 'live:2026-12-17:IWM%' OR key LIKE 'live:2026-12-17:QQQ%bear_call%'")
            self.j.db.commit()
            self.j.set("fix:bear_retry_1217", now.isoformat())
        if not self.j.get("tg_test:2026-12-17"):
            self.j.set("tg_test:2026-12-17", now.isoformat(timespec="seconds"))
            self.notify("Test from your trading bot: if you can read this, Telegram alerts are working.")
            self.mark_changes()
        slot = due_slot(now)
        if slot and self.trading_day(now.date()) and not self.j.get(f"ran:{slot}:{now.date().isoformat()}"):
            print(f"{slot} is due at {now:%H:%M} ET, running it.")
            self.run(slot)
            return
        if self.md and in_live_window(now) and self.md.market_open():
            last = self.j.get("last_full_scan")
            due = not last or (now - dt.datetime.fromisoformat(last)).total_seconds() >= FULL_SCAN_EVERY_S
            if due:
                self.live_scan()
            else:
                self.fast_check()
            return
        sess = extended_session(now)
        if self.md and sess and self.trading_day(now.date()):
            self.extended_check(sess)
            return
        self.handle_messages()
        self.intraday()

    def extended_check(self, session: str) -> None:
        """Pre-market and after-hours: take profit or cut a momentum stock that hits its level,
        with a limit order the extended session accepts. Options can't trade then, so only stocks."""
        import types
        now = now_et()
        self.handle_messages()
        out = self.paper_sync()
        label = "Pre-market" if session == "pre" else "After-hours"
        for p in self.j.open_positions():
            if p.structure != "stock" or p.status != "open":
                continue
            try:
                q = self.md.quotes([p.ticker]).get(p.ticker) or {}
            except Exception:
                continue
            bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
            if bid <= 0:
                continue
            mid = (bid + ask) / 2 if ask > 0 else bid
            if p.target_price and bid >= p.target_price:
                reason, limit = "target", bid
            elif p.stop_price and mid <= p.stop_price:
                reason, limit = "stop", bid * 0.99  # a little under the bid so it actually fills
            else:
                continue
            word = "hit its target" if reason == "target" else "fell through its stop"
            if self.paper and p.mode == "paper":
                try:
                    msg = self.paper.exit(types.SimpleNamespace(position=p, debit=None), reason,
                                          session=session, limit=limit)
                    if msg:
                        out.append(f"{label}: {p.label()} {word} (bid {bid:.2f}). {msg}")
                        self.j.event("Risk and journal", f"{label} {reason} exit: {p.label()} at {limit:.2f}")
                except Exception as e:
                    out.append(f"{label}: {p.label()} {word} but the paper account didn't take an "
                               f"extended-hours order ({str(e)[:80]}). The bot will act at the open.")
            elif self.j.alert_once(f"ext:{now.date()}:{session}:{p.id}:{reason}"):
                out.append(f"{label}: {p.label()} {word}, bid {bid:.2f}. To act now, sell with a limit order "
                           f"set to extended hours (stop orders don't fire outside 9:30 to 4:00).")
        if out:
            self.notify("\n".join(out))
        checks, _, open_pnl = self.monitor(act=False)
        self.j.snapshot_equity(open_pnl)
        self.write_state(checks, [], [], slot="check")

    @property
    def delayed_data(self) -> bool:
        return bool(self.md) and getattr(self.md, "env", "sandbox") == "sandbox"

    def zerodte_tickets(self, now) -> list[dict]:
        """SPY/QQQ opening range breakout with the daily and 15-minute trends agreeing
        (see strats.build_zerodte). One entry per ticker per day."""
        out, notes, detail = [], {}, {}
        day = now.date().isoformat()
        if "zerodte" not in ACTIVE_SLEEVES:
            return out
        if not (strats.ZDTE_WINDOW[0] <= (now.hour, now.minute) <= strats.ZDTE_WINDOW[1]):
            self._zdte = {"date": day, "notes": {tk: f"Trades only {strats.window_text(tk)}"
                                                 for tk in strats.ZDTE_TICKERS}}
            return out
        # Size each trade to its own budget, then to what's left under the position limits
        # (per breakout, SPY+QQQ the same way, total; see limits.py). Tickets planned earlier in
        # this run count too, so a breakout's spread, call and ETF share one budget.
        from . import limits
        eq = self.j.book_equity()
        held = self.j.open_positions()
        planned: list[dict] = []
        for tk in strats.ZDTE_TICKERS:
            try:
                spread_done = bool(self.j.get(f"zerodte_taken:{day}:{tk}") or self.j.get(f"orb_taken:{day}:{tk}"))
                long_done = (tk not in strats.ORB_LONG_TICKERS or "orblong" not in ACTIVE_SLEEVES
                             or bool(self.j.get(f"orblong_taken:{day}:{tk}")))
                lev_done = "lev3x" not in ACTIVE_SLEEVES or bool(self.j.get(f"lev3x_taken:{day}:{tk}"))
                if spread_done or self.j.get(f"orblong_taken:{day}:{tk}") or self.j.get(f"lev3x_taken:{day}:{tk}"):
                    # One entry per breakout: whatever fit the limits went in together when the
                    # signal fired; nothing is added later in the day (a stopped-out spread
                    # frees its budget, but not for a late call on the same signal).
                    notes[tk] = "Already traded today"
                    continue
                w = strats.zdte_window(tk)
                if not (w[0] <= (now.hour, now.minute) <= w[1]):
                    notes[tk] = f"Window closed ({strats.window_text(tk)})"
                    continue
                if day not in (self.md.expirations(tk) or []):
                    notes[tk] = "No contract expiring today"
                    continue
                key = f"orb_daily2:{day}:{tk}"
                cached = self.j.get(key)
                if cached is None:
                    dc, da = strats.daily_numbers(self.md.daily_history(tk, days=60), day)
                    self.j.set(key, json.dumps([dc, da]))
                else:
                    dc, da = json.loads(cached)
                up = None if dc is None else dc > da
                start = (now - dt.timedelta(days=6)).strftime("%Y-%m-%d") + " 09:30"
                b15 = self.md.timesales(tk, start, f"{day} {now:%H:%M}", interval="15min")
                mc, me = strats.m15_numbers(b15, now)
                m15 = None if mc is None else mc > me
                bars = self.md.timesales(tk, f"{day} 09:30", f"{day} {now:%H:%M}")
                price = self.price(tk)
                hi, lo, vwap, _ = momentum.opening_range(bars)
                ctx = {"daily_close": dc, "daily_avg": da, "m15_close": mc, "m15_ema": me}
                detail[tk] = {"price": price, "or_high": hi, "or_low": lo, "vwap": vwap, **ctx,
                              "at": now.strftime("%I:%M %p").lstrip("0")}
                chain = self.md.chain(tk, day)
                # First the signal alone (no budget), to learn the direction; then size to the limits.
                t0, why0 = strats.build_zerodte(tk, price, bars, up, m15, chain, day, 10_000, now, ctx=ctx)
                if t0 is None:
                    notes[tk] = why0 if not spread_done else "Spread already traded today"
                    continue
                bull = t0["direction"] == "bullish"

                def left():
                    return limits.room(held + planned, eq, tk, bull)

                def full(r):
                    if r["slots_left"] <= 0:
                        return f"{limits.MAX_SAMEDAY_OPEN} same-day trades already open"
                    if r["dollars"] < 1:
                        return (f"position limits full (left: breakout ${max(r['signal'], 0):.0f}, same way "
                                f"${max(r['direction'], 0):.0f}, total ${max(r['total'], 0):.0f})")
                    return None
                r = left()
                if full(r):
                    notes[tk] = "Signal fired, no trade: " + full(r)
                    continue
                t = None
                if not spread_done:
                    cap = min(risk.trade_cap(eq, "zerodte"), r["dollars"])
                    t, why = strats.build_zerodte(tk, price, bars, up, m15, chain, day, cap, now, ctx=ctx)
                    notes[tk] = "Ticket built" if t else why
                    if t:
                        out.append(t)
                        planned.append(t)
                else:
                    notes[tk] = "Spread already traded today"
                if not long_done:
                    r = left()
                    if full(r):
                        notes[tk] += " · call/put: " + full(r)
                    else:
                        lcap = min(risk.trade_cap(eq, "orblong"), r["dollars"])
                        lt, lwhy = strats.build_orb_long(t0, price, chain, lcap)
                        notes[tk] += " · call/put: " + ("ticket built" if lt else lwhy)
                        if lt:
                            out.append(lt)
                            planned.append(lt)
                if not lev_done:
                    etf = strats.LEV_ETFS[tk][0 if bull else 1]
                    r = left()
                    if full(r):
                        notes[tk] += f" · {etf}: " + full(r)
                    else:
                        q = (self.md.quotes_bulk([etf]) or {}).get(etf) or {}
                        et, ewhy = strats.build_lev3x(t0, q, eq, r["dollars"], now.date())
                        notes[tk] += f" · {etf}: " + ("ticket built" if et else ewhy)
                        if et:
                            out.append(et)
                            planned.append(et)
            except Exception as e:
                notes[tk] = f"Data error: {str(e)[:80]}"
        self._zdte = {"date": day, "notes": notes, "detail": detail}
        return out

    def swing_tickets(self, now) -> list[dict]:
        """Near the close: SPY/QQQ call spreads about 45 days out on a dip or a 20-day high in an uptrend."""
        return self._daily_setup(now, "swing", strats.SWING_TICKERS, strats.SWING_WINDOW, strats.SWING_DTE, 45,
                                 strats.swing_signal, strats.build_swing, "swing")

    def bear_tickets(self, now) -> list[dict]:
        """Near the close: QQQ/IWM bear call spreads about 30 days out when overbought in a downtrend."""
        return self._daily_setup(now, "credit", strats.BEAR_TICKERS, strats.BEAR_WINDOW, strats.BEAR_DTE, 30,
                                 strats.bear_signal, strats.build_bearcall, "bear")

    def _daily_setup(self, now, sleeve, tickers, window, dte_range, aim, signal_fn, build_fn, tag) -> list[dict]:
        out = []
        from . import session
        window = (session.at(*window[0]), session.at(*window[1]))
        if sleeve not in ACTIVE_SLEEVES or not (window[0] <= (now.hour, now.minute) <= window[1]):
            return out
        day = now.date().isoformat()
        cap = min(risk.trade_cap(self.j.book_equity(), sleeve), self._room())
        notes = json.loads(self.j.get(f"{tag}_notes:{day}") or "{}")
        detail = json.loads(self.j.get(f"{tag}_detail:{day}") or "{}")
        for tk in tickers:
            try:
                daily = self.md.daily_history(tk, days=420)
                closes = [float(b["close"]) for b in daily if str(b.get("date", ""))[:10] < day]
                price = self.price(tk)
                closes.append(price)
                detail[tk] = {**strats.swing_numbers(closes), "at": now.strftime("%I:%M %p").lstrip("0")}
                sig, why = signal_fn(closes)
                if not sig:
                    notes[tk] = why
                    continue
                exps = []
                for e in self.md.expirations(tk) or []:
                    d = (dt.date.fromisoformat(e) - now.date()).days
                    if dte_range[0] <= d <= dte_range[1]:
                        exps.append((abs(d - aim), e, d))
                if not exps:
                    notes[tk] = f"No expiration {dte_range[0]} to {dte_range[1]} days out"
                    continue
                _, exp, dte = min(exps)
                t, why = build_fn(tk, price, closes, self.md.chain(tk, exp), exp, dte, cap, now.date())
                notes[tk] = "Ticket built" if t else why
                if t:
                    out.append(t)
            except Exception as e:
                notes[tk] = f"Data error: {str(e)[:80]}"
        self.j.set(f"{tag}_notes:{day}", json.dumps(notes))
        self.j.set(f"{tag}_detail:{day}", json.dumps(detail))
        return out

    def _shadow(self, now) -> list[str]:
        """5-minute vs 1-minute entry shadow test (agent/shadow.py). No orders; can never stop a run."""
        try:
            from . import shadow
            return shadow.tick(self, now)
        except Exception as e:
            print(f"Shadow test skipped: {e}")
            return []

    def _shadow_summary(self):
        try:
            from . import shadow
            return shadow.summary(self.j)
        except Exception as e:
            print(f"Shadow summary skipped: {e}")
            return None

    def _day_stopped(self, today: str) -> bool:
        """True once today's P&L (realized + open) reaches -DAY_STOP_PCT of the day's starting equity."""
        now_eq = self.j.book_equity() + (getattr(self, "open_pnl_now", 0.0) or 0.0)
        key = f"day_start_eq:{today}"
        start = self.j.get(key)
        if start is None:
            self.j.set(key, f"{now_eq:.2f}")
            return False
        start = float(start)
        return start > 0 and now_eq - start <= -DAY_STOP_PCT * start

    def _room(self) -> float:
        """Dollars of risk still allowed under the total-risk limit."""
        eq = self.j.book_equity()
        used = sum(p.max_loss or 0 for p in self.j.open_positions())
        return max(0.0, TOTAL_RISK_PCT * eq - used)

    def live_scan(self) -> None:
        """Full scan during market hours. Only new setups reach Telegram, and in paper
        mode a setup that passes every check is placed right away."""
        now = now_et()
        self.handle_messages()
        out = self.paper_sync()
        checks, alerts, open_pnl = self.monitor(act=True)
        out += alerts
        self.j.snapshot_equity(open_pnl)
        candidates = scanner.scan(self.md, self.j, limit=0)
        mrows, mtix = None, []
        if "momentum" in ACTIVE_SLEEVES:
            try:
                mrows, mtix = momentum.scan(self.md, self.j, self.sec.finnhub_key, self.j.book_equity(),
                                            self.earnings, mode="live", now=now)
            except Exception as e:
                print(f"Momentum sweep skipped: {e}")
        ztix = self.zerodte_tickets(now)
        out += self._shadow(now)
        stix = self.swing_tickets(now) + self.bear_tickets(now)
        tickets = self.build_tickets(candidates, extra=mtix + ztix + stix, record=False)
        today = now.date().isoformat()
        self.j.set("last_full_scan", now.isoformat(timespec="seconds"))
        acted, notes = self.act_on(tickets, now)
        out += notes
        if out:
            self.notify(f"Live scan · {now:%I:%M %p}\n\n" + "\n\n".join(out))
        counts = {k: sum(1 for c in candidates if c.status == k) for k in ("ready", "watch", "blocked")}
        print(f"Live scan: {len(candidates)} tickers, {counts['ready']} credit-ready, {len(tickets)} tickets, "
              f"{acted} new")
        if acted or not self.j.get(f"live_logged:{today}"):
            self.j.event("Scanner", "Live scanning: full scan every 5 minutes, positions every minute" if not acted
                         else f"Live scan: {acted} new setup(s)")
            self.j.set(f"live_logged:{today}", "1")
        self.write_state(checks, candidates, tickets, slot="scan", momentum_rows=mrows)

    def fast_check(self) -> None:
        """1-minute run: positions, momentum watchlist breakouts and 0DTE. Quiet unless something happens."""
        import types
        now = now_et()
        self.handle_messages()
        out = self.paper_sync()
        checks, alerts, open_pnl = self.monitor(act=True)
        out += alerts
        mtix = []
        if "momentum" in ACTIVE_SLEEVES:
            try:
                mtix = momentum.fast_breakouts(self.md, self.j, self.j.book_equity(), self.earnings, now)
            except Exception as e:
                print(f"Watchlist check skipped: {e}")
        ztix = self.zerodte_tickets(now)
        out += self._shadow(now)
        tickets = self.build_tickets([], extra=mtix + ztix, record=False) if (mtix or ztix) else []
        acted, notes = self.act_on(tickets, now)
        out += notes
        if out:
            self.notify(f"Check · {now:%I:%M %p}\n\n" + "\n\n".join(out))
        print(f"Fast check: {len(checks)} positions, {len(mtix)} breakout(s), {len(ztix)} 0DTE, {acted} new")
        self.write_state(checks, [], [], slot="fast", open_pnl_now=open_pnl)

    def act_on(self, tickets, now) -> tuple[int, list[str]]:
        """Place (paper) or announce (alerts) each new proposed ticket once a day."""
        today = now.date().isoformat()
        acted, out = 0, []
        for t, gate, status in tickets:
            if status != "proposed":
                continue
            # Momentum stocks move too fast for 15-minute-delayed sandbox quotes: by the time
            # a spike shows up here it's often already over. They stay on the site, and the
            # after-close sweep (full daily bars) is still how momentum trades get picked.
            if self.j.get(f"pause_new:{today}"):
                # Asked for no new trades today (Dec 24: flat into the half-day close).
                continue
            if self._day_stopped(today):
                if self.j.alert_once(f"daystop:{today}"):
                    out.append(f"Down {DAY_STOP_PCT * 100:.0f}% or more today, so no new trades until tomorrow. "
                               "Open positions keep their stops and exits.")
                continue
            if self.delayed_data:
                # Every entry is priced and timed off the live feed; never open a trade on delayed data.
                if self.j.alert_once(f"delayed:{today}"):
                    out.append("Live price feed is down, so no new trades open until it's back. "
                               f"Open positions are still watched. ({getattr(self, 'data_problem', '') or 'no live token'})")
                continue
            key = f"live:{today}:{ticket_key(t)}"
            if self.j.get(key):
                continue
            label = f"{t['ticker']} {t['structure'].replace('_', ' ')} ({SLEEVES[t.get('sleeve', 'credit')]['label'].lower()})"
            if self.paper:
                # Re-check against what's open now, since an earlier entry in this loop may have used the slot.
                equity = self.j.book_equity()
                gate = risk.gate(t, self.j.open_positions(), equity)
                if not risk.gate_passed(gate):
                    continue
                tid = self.j.add_ticket(t, "proposed", gate)
                t["ticket_id"] = tid
                try:
                    out.append(self.paper.enter(t))
                    self.j.set_ticket_status(tid, "placed")
                    if t.get("sleeve") in ("zerodte", "orblong", "lev3x"):
                        self.j.set(f"{t['sleeve']}_taken:{today}:{t.get('signal_ticker', t['ticker'])}", now.isoformat())
                    self.j.event("Main agent", f"Live scan placed a paper order: {label}")
                except Exception as e:
                    out.append(f"{t['ticker']}: couldn't place the paper order ({e}).")
                    continue    # not marked as done, so the next scan can try again
            else:
                self.j.add_ticket(t, "proposed", gate)
                out.append("NEW SETUP\n" + analyst.ticket_text(t))
                self.j.event("Main agent", f"Live scan found a new setup: {label}")
            self.j.set(key, now.isoformat())
            if t.get("sleeve") in ("zerodte", "orblong", "lev3x"):
                self.j.set(f"{t['sleeve']}_taken:{today}:{t.get('signal_ticker', t['ticker'])}", now.isoformat())
            acted += 1
        return acted, out

    def run(self, slot: str, force: bool = False) -> None:
        now = now_et()
        if not force:
            if not in_window(slot, now):
                print(f"Outside the {slot} window at {now:%H:%M} ET, skipping.")
                return
            if not self.trading_day(now.date()):
                print("Market closed today, skipping.")
                return
            key = f"ran:{slot}:{now.date().isoformat()}"
            if self.j.get(key):
                print(f"{slot} already ran today.")
                return
            self.j.set(key, now.isoformat())

        self.handle_messages()
        notes = self.paper_sync()
        market_open = bool(self.md and self.md.market_open())
        checks, alerts, open_pnl = self.monitor(act=market_open)
        alerts = notes + alerts
        self.j.snapshot_equity(open_pnl)

        if slot == "lunch":
            if market_open:
                alerts += self.paper_entries()
            if alerts:
                self.notify("Lunch check\n\n" + "\n".join(alerts))
            else:
                print("Lunch check: nothing hit, no alert sent.")
            self.j.event("Risk and journal", "Lunch check: " + (f"{len(alerts)} update(s) sent" if alerts
                                                                  else "no stops or targets hit"))
            checks, _, _ = self.monitor()
            self.write_state(checks, [], [], slot=slot)
            return

        parts = []
        if not self.md:
            parts.append("Market data isn't connected yet. Add the Tradier token to start scanning.")
        if alerts:
            parts.append("ALERTS\n" + "\n".join(alerts))
        parts.append("POSITIONS\n" + self.positions_text(checks))

        candidates, tickets, mrows = [], [], None
        if slot == "close" and self.md:
            candidates = scanner.scan(self.md, self.j, limit=0)
            mtix = []
            if "momentum" in ACTIVE_SLEEVES:
                try:
                    mrows, mtix = momentum.scan(self.md, self.j, self.sec.finnhub_key, self.j.book_equity(),
                                                self.earnings)
                except Exception as e:
                    mrows = []
                    parts.append(f"Momentum sweep skipped: {str(e)[:120]}")
            tickets = self.build_tickets(candidates, extra=mtix)
            counts = {k: sum(1 for c in candidates if c.status == k) for k in ("ready", "watch", "blocked")}
            swept = json.loads(self.j.get("momentum_swept") or "{}")
            self.j.event("Scanner", f"Scanned {len(candidates)} option tickers ({counts['ready']} credit-ready, "
                         f"{counts['blocked']} blocked) and swept {swept.get('quoted', 0)} stocks for volume spikes "
                         f"({swept.get('spikes', 0)} found)")
            proposed = [x for x in tickets if x[2] == "proposed"]
            for sleeve in SLEEVE_ORDER:
                top = next((t for t, _, st in tickets if t.get("sleeve") == sleeve and st == "proposed"), None)
                if top:
                    who = "Scanner" if sleeve == "momentum" else "Greeks analyst"
                    self.j.event(who, f"{SLEEVES[sleeve]['label']}: {top['ticker']} "
                                      f"{top['structure'].replace('_', ' ')}, max loss ${top['max_loss']:.0f}")
            self.j.event("Main agent", f"{len(proposed)} ticket(s) passed every check across all strategies"
                         if proposed else "No ticket passed every check today")
            parts.append(f"SCANNER\n{len(candidates)} option tickers · {counts['ready']} credit-ready · "
                         f"{counts['blocked']} blocked\nMomentum sweep: {swept.get('quoted', 0)} stocks, "
                         f"{swept.get('spikes', 0)} volume spikes")
            for sleeve in [x for x in SLEEVE_ORDER if x in ACTIVE_SLEEVES and x not in ("zerodte", "orblong", "lev3x", "swing")]:
                mine = [x for x in tickets if x[0].get("sleeve") == sleeve]
                best = [x for x in mine if x[2] == "proposed"][:2]
                head = SLEEVES[sleeve]["label"].upper()
                if best:
                    parts.append(f"{head} · READY\n\n" + "\n\n".join(
                        f"{i + 1}) {analyst.ticket_text(t)}" for i, (t, _, _) in enumerate(best)))
                elif mine:
                    t, gc, _ = mine[0]
                    parts.append(f"{head}\n{len(mine)} ticket(s), none passed every check. "
                                 f"Closest: {t['ticker']} ({'; '.join(g['detail'] for g in gc if not g['passed'])})")
                else:
                    parts.append(f"{head}\nNo setups today.")
            s = self.j.stats()
            if s["trades"]:
                aw = "n/a" if s["avg_win"] is None else f"${s['avg_win']:.2f}"
                al = "n/a" if s["avg_loss"] is None else f"${s['avg_loss']:.2f}"
                parts.append(f"JOURNAL\n{s['trades']} trades · win rate {s['win_rate']}% · avg win {aw} · avg loss {al}")

        if slot == "close" and self.paper and tickets:
            parts.append("PAPER MODE\nAt the 12:15 PM run tomorrow I'll re-check every READY ticket with fresh "
                         "prices and place the ones that still pass in your Tradier paper account.")

        if slot == "premarket":
            parts.append("TODAY'S PLAN\nSPY/QQQ opening range breakout: SPY 10:00 AM to 3:00 PM, QQQ 10:00 to 11:30 AM, only when the 5-minute "
                         "break, the 15-minute trend and the daily trend all point the same way. Swing call "
                         "spreads: checked at 3:30 PM for a dip or a 20-day high in an uptrend.")
        if slot == "premarket" and "momentum" in ACTIVE_SLEEVES:
            names = momentum.build_watchlist(self.j, now.date())
            self.j.event("Scanner", f"Momentum watchlist: {len(names)} name(s) from yesterday's strong closes; "
                                    "gappers join at the open")
            parts.append("MOMENTUM WATCHLIST\n" + ("\n".join(f"{n['ticker']}: {n['source']}" for n in names)
                                                   if names else "No strong closers from yesterday. Gappers join "
                                                                 "at the open.") +
                         "\nBuys only on a break above the 9:30 to 10:00 range high, above VWAP, after 10:00.")

        if slot == "premarket" and self.md:
            recent = self.j.db.execute(
                "SELECT ticker, status FROM tickets WHERE created_at >= ? AND status IN ('proposed','queued')",
                ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=20)).isoformat(),)).fetchall()
            if recent:
                parts.append("FROM LAST NIGHT\n" + "\n".join(f"{r['ticker']}: {r['status']}" for r in recent) +
                             "\nCheck the live price on Robinhood before placing. Reply 'filled ...' after a fill.")

        equity = self.j.book_equity() + open_pnl
        header = (f"{'Pre-market brief' if slot == 'premarket' else 'After-close review'} · "
                  f"{now:%a %b %d} · equity ${equity:.0f}")
        report = header + "\n\n" + "\n\n".join(parts)
        note = writer.summarize(report, self.sec.anthropic_api_key, self.sec.anthropic_model)
        footer = ("Paper mode: the bot trades your Tradier sandbox. Real money stays manual."
                  if self.paper else "Analysis only, not financial advice. You place every order.")
        self.notify((note + "\n\n" if note else "") + report + "\n\n" + footer)
        self.j.event("Telegram", f"{'Pre-market brief' if slot == 'premarket' else 'After-close review'} sent")
        self.write_state(checks, candidates, tickets, slot=slot, momentum_rows=mrows)

    def mark_changes(self) -> None:
        """Tell the workflow whether the journal changed. Quiet 1-minute runs change nothing, so they
        don't add a commit; the website's live copy is published every run either way."""
        changed = self.j.db.total_changes > self._changes0
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        marker = os.path.join(os.path.dirname(DB_PATH) or ".", ".commit")
        if changed:
            open(marker, "w").write("1")
        elif os.path.exists(marker):
            os.remove(marker)

    def _prev_state(self) -> dict:
        try:
            with open(STATE_PATH) as f:
                return json.load(f)
        except Exception:
            return {}

    def _detail(self, p, c=None, events: int = 20) -> dict:
        """Everything behind one position for the website's detail view: the setup and checks that
        opened it, the fills, the exit plan and its journal lines."""
        try:
            tk = self.j.ticket_for(p) or {}
        except Exception:
            tk = {}
        fill = p.credit
        planned = p.limit_price
        slip = None
        if fill is not None and planned:
            slip = round((fill - planned) if (p.kind or "credit") != "credit" else (planned - fill), 2)
        return {
            "opened_at": p.opened_at, "closed_at": p.closed_at, "planned": planned, "fill": fill,
            "fill_model": p.fill_model, "slippage": slip, "close_price": p.close_debit,
            "legs": [{k: x.get(k) for k in ("occ", "type", "strike", "side")} for x in (p.order_legs or [])],
            "max_profit": p.max_profit, "stop_at": p.stop_at, "target_at": p.target_at, "exit_dte": p.exit_dte,
            "hold_until": p.hold_until, "width": p.width, "orig_qty": p.orig_qty,
            "banked": p.realized_partial, "underlying": c.price if c else None, "value_now": c.debit if c else None,
            "why": tk.get("reason"), "technicals": tk.get("technicals"), "liquidity": tk.get("liquidity"),
            "pop": tk.get("pop"), "signal": tk.get("signal"), "gate": tk.get("gate"),
            "ticket_at": tk.get("ticket_created_at"), "ta_score": tk.get("ta_score"),
            "events": self.j.events_for(p, events),
        }

    def write_state(self, checks, candidates, tickets, slot: str = "", momentum_rows=None,
                    open_pnl_now: float | None = None) -> None:
        """Snapshot for the website. Runs that don't scan keep the last scan's results."""
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        prev = self._prev_state()
        eq = self.j.book_equity()
        open_pnl = round(sum(c.pnl or 0 for c in checks), 2)
        by_id = {c.position.id: c for c in checks}
        positions = []
        for p in self.j.open_positions():
            c = by_id.get(p.id)
            stop = p.stop_at if p.stop_at is not None else credit_stop(p.credit, p.max_loss, p.qty)
            target = (p.target_at if p.target_at is not None
                      else round(RULES.profit_target_pct_of_credit * p.credit * 100 * p.qty, 2))
            positions.append({
                "id": p.id, "ticker": p.ticker, "label": p.label(), "structure": p.structure, "status": p.status,
                "sleeve": p.sleeve or "credit", "kind": p.kind or "credit", "mode": p.mode,
                "expiration": p.expiration, "dte": p.dte if p.structure != "stock" else None,
                "credit": p.credit, "qty": p.qty, "shares": p.shares, "max_loss": p.max_loss,
                "stop": stop, "target": target, "stop_price": p.stop_price, "target_price": p.target_price,
                "pnl": c.pnl if c else None, "distance_pct": c.distance_pct if c else None,
                "tp_stage": p.tp_stage or 0, "orig_qty": p.orig_qty, "banked": p.realized_partial or 0,
                "next_tp": (lambda lv: lv[p.tp_stage or 0] if lv and (p.tp_stage or 0) < len(lv) else None)(
                    ladder.stage_levels(p) if p.r_unit else []),
                "next_tp_pct": ladder.next_pct(p) if p.r_unit else None,
                "detail": self._detail(p, c)})
        curve = self.j.equity_curve()
        if candidates:
            def shown(c):
                # The scanner rates every ticker, but only QQQ/IWM bear calls, SPY/QQQ ORB and swing
                # spreads trade. A "ready" chart on anything else is information, not a trade.
                tradable = any(k in ACTIVE_SLEEVES for k in ("debit", "options", "momentum"))
                if c.status == "ready" and not tradable:
                    return "scan only"
                return c.status
            cands = [{"ticker": c.ticker, "status": shown(c), "bias": c.bias, "iv_rank": c.iv_rank,
                      "iv_source": c.iv_rank_source, "em_pct": c.em_pct, "note": c.note,
                      "rel_volume": c.rel_volume, "avg_volume": c.avg_volume,
                      "notes": getattr(c, "sleeve_notes", {}),
                      "ta": {k: (c.ta or {}).get(k) for k in ("bias", "bull", "bear", "range", "range_max", "rsi",
                                                             "adx", "rs_vs_spy", "candle", "sweep", "factors",
                                                             "range_checks")}} for c in candidates]
            tix = [{**{k: v for k, v in t.items() if k not in ("occ", "order_legs")}, "status": s, "gate": g}
                   for t, g, s in tickets]
            scanned_at = now_et().isoformat(timespec="minutes")
        else:
            cands, tix, scanned_at = prev.get("candidates", []), prev.get("tickets", []), prev.get("scanned_at")
        mom = {"rows": momentum_rows, "swept": json.loads(self.j.get("momentum_swept") or "{}")} \
            if momentum_rows is not None else dict(prev.get("momentum", {"rows": [], "swept": {}}))
        now = now_et()
        today_iso = now.date().isoformat()
        wr = momentum.LAST_WATCH_ROWS
        prev_mom = prev.get("momentum") or {}
        if wr.get("date") == today_iso:
            mom["watchlist"] = wr.get("rows", [])
        elif prev_mom.get("watch_date") == today_iso and prev_mom.get("watchlist"):
            mom["watchlist"] = prev_mom["watchlist"]
        else:
            names = json.loads(self.j.get(f"mom_watch:{today_iso}") or "[]")
            mom["watchlist"] = [{"ticker": n["ticker"], "source": n["source"], "note": "Waiting for the open"}
                                for n in names]
        mom["watch_date"] = today_iso
        zn = getattr(self, "_zdte", None) or {}
        if zn.get("date") == today_iso:
            pz = prev.get("zerodte") or {}
            keep = pz.get("detail", {}) if pz.get("date") == today_iso else {}
            notes = dict(zn.get("notes", {}))
            if not zn.get("detail") and keep:
                # Outside the window: keep the last levels so the detail view still shows them.
                old = pz.get("notes", {})
                notes = {tk: f"Window closed. Last check {keep[tk].get('at', '')}: {old.get(tk, '')}"
                         if tk in keep and not str(old.get(tk, "")).startswith("Window closed") else old.get(tk, v)
                         for tk, v in notes.items()}
            zerodte = {"notes": notes, "detail": zn.get("detail") or keep, "date": today_iso}
        else:
            pz = prev.get("zerodte") or {}
            zerodte = pz if pz.get("date") == today_iso else {"notes": {}, "date": today_iso}

        # Minute-by-minute series for today's charts (kept in the website state, not the journal).
        stamp = now.strftime("%H:%M")
        total = round(eq + open_pnl, 2)
        ei = prev.get("equity_intraday") or {}
        if ei.get("date") != today_iso:
            ei = {"date": today_iso, "points": []}
        pts = ei["points"]
        if pts and pts[-1][0] == stamp:
            pts[-1] = [stamp, total]
        else:
            pts.append([stamp, total])
        ei["points"] = pts[-900:]
        ph = prev.get("pnl_history") or {}
        if ph.get("date") != today_iso:
            ph = {"date": today_iso, "series": {}}
        series = {}
        for pos in positions:
            if pos["pnl"] is None:
                continue
            arr = list(ph["series"].get(str(pos["id"]), []))
            if arr and arr[-1][0] == stamp:
                arr[-1] = [stamp, pos["pnl"]]
            else:
                arr.append([stamp, pos["pnl"]])
            series[str(pos["id"])] = arr[-900:]
        ph["series"] = series
        closed = self.j.closed_positions()
        sleeves = {}
        for key, cfg in SLEEVES.items():
            mine = [p for p in positions if p["sleeve"] == key]
            sleeves[key] = {
                "label": cfg["label"], "risk_pct": cfg["risk_pct"], "cap": risk.trade_cap(eq, key),
                "max_positions": cfg["max_positions"], "at_risk": round(sum(p["max_loss"] for p in mine), 2),
                "active": key in ACTIVE_SLEEVES,
                "open_pnl": round(sum(p["pnl"] or 0 for p in mine), 2), "stats": self.j.stats(key),
                "realized": round(sum(p.realized or 0 for p in closed if (p.sleeve or "credit") == key), 2)}
        state = {
            "updated": now_et().isoformat(timespec="minutes"),
            "slot": slot,
            "mode": self.mode,
            "data_feed": "delayed" if self.delayed_data else "live",
            "telegram": json.loads(self.j.get("tg_last") or "null"),
            "settings": {"starting_capital": RULES.starting_capital, "goal": 1000, "goal_days": 182,
                         "risk_pct": RULES.risk_per_trade_pct, "cap": risk.trade_cap(eq),
                         "max_positions": sum(c["max_positions"] for k, c in SLEEVES.items() if k in ACTIVE_SLEEVES),
                         "total_risk_pct": TOTAL_RISK_PCT,
                         "signal_risk_pct": SIGNAL_RISK_PCT, "same_dir_risk_pct": SAME_DIR_RISK_PCT,
                         "max_sameday_open": MAX_SAMEDAY_OPEN, "day_stop_pct": DAY_STOP_PCT,
                         "sameday_open": sum(1 for p in self.j.open_positions() if p.sleeve in SAMEDAY_SLEEVES),
                         "start_date": curve[0]["date"] if curve else dt.date.today().isoformat()},
            "book_equity": eq,
            "open_pnl": open_pnl,
            "equity": round(eq + open_pnl, 2),
            "at_risk": round(sum(p["max_loss"] for p in positions), 2),
            "positions": positions,
            "sleeves": sleeves,
            "scanned_at": scanned_at,
            "candidates": cands,
            "tickets": tix,
            "momentum": mom,
            "zerodte": zerodte,
            "shadow": self._shadow_summary(),
            "swing": {"date": today_iso, "notes": json.loads(self.j.get(f"swing_notes:{today_iso}") or "{}"),
                      "detail": json.loads(self.j.get(f"swing_detail:{today_iso}") or "{}")},
            "bear": {"date": today_iso, "notes": json.loads(self.j.get(f"bear_notes:{today_iso}") or "{}"),
                     "detail": json.loads(self.j.get(f"bear_detail:{today_iso}") or "{}")},
            "active_sleeves": sorted(ACTIVE_SLEEVES),
            "equity_intraday": ei,
            "pnl_history": ph,
            "stats": self.j.stats(),
            "closed": [{"id": p.id, "ticker": p.ticker, "label": p.label(), "closed_at": p.closed_at,
                        "realized": p.realized, "exit_reason": p.exit_reason, "credit": p.credit,
                        "debit": p.close_debit, "mode": p.mode, "sleeve": p.sleeve or "credit",
                        "structure": p.structure, "kind": p.kind, "qty": p.qty, "shares": p.shares,
                        "max_loss": p.max_loss, "expiration": p.expiration, "stop_price": p.stop_price,
                        "target_price": p.target_price, "stop": p.stop_at, "target": p.target_at,
                        "tp_stage": p.tp_stage,
                        "detail": self._detail(p, None, events=12) if i < 25 else None}
                       for i, p in enumerate(closed[:40])],
            "equity_curve": curve,
            "events": self.j.events(25),
        }
        with open(STATE_PATH, "w") as f:
            json.dump(_clean(state), f, indent=2, default=str, allow_nan=False)


def paper_check(desk) -> int:
    """Confirm the sandbox account accepts spread orders, using preview (nothing is submitted)."""
    if not desk.broker:
        print("No TRADIER_TOKEN set.")
        return 1
    from .paper import Paper, entry_legs
    pp = Paper(desk.broker, desk.j, desk.sec.tradier_env, live=desk.md)
    acct = pp.account()
    print(f"Sandbox account found: ...{acct[-4:]}")
    exp, dte = scanner.pick_expiration(desk.md.expirations("SPY"))
    chain = desk.md.chain("SPY", exp)
    price = desk.price("SPY") or 0
    puts = sorted([o for o in chain if o.option_type == "put" and o.strike < price * 0.95], key=lambda o: -o.strike)
    short, long_ = puts[0], next(o for o in puts if o.strike < puts[0].strike)
    legs = entry_legs({"short_put": short.symbol, "long_put": long_.symbol})
    res = desk.broker.place_spread(acct, "SPY", legs, 1, 0.10, "credit", preview=True)
    print(f"Preview of SPY {short.strike:g}/{long_.strike:g} put spread exp {exp}: {res}")
    msg = (f"Paper check passed. Your Tradier sandbox account (ending {acct[-4:]}) accepts spread orders. "
           "This was a preview only, nothing was placed." if res.get("status") == "ok" else
           f"Paper check: Tradier answered {res}")
    desk.tg.send(msg)
    desk.j.event("Main agent", "Paper account connected and checked")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("slot", choices=list(SLOTS))
    r.add_argument("--force", action="store_true")
    sub.add_parser("messages")
    sub.add_parser("auto")
    sub.add_parser("chat-id")
    sub.add_parser("paper-check")
    a = ap.parse_args(argv)

    if a.cmd == "chat-id":
        sec = secrets()
        tg = Telegram(sec.telegram_bot_token, "")
        seen = {}
        for u in tg.updates(None):
            chat = (u.get("message") or {}).get("chat") or {}
            if chat.get("id"):
                seen[chat["id"]] = chat.get("first_name") or chat.get("username") or ""
        print("\n".join(f"chat id {k} ({v})" for k, v in seen.items()) or
              "No messages yet. Send your bot any message in Telegram, then run this again.")
        return 0

    desk = Desk()
    if a.cmd == "paper-check":
        return paper_check(desk)
    try:
        if a.cmd == "messages":
            desk.handle_messages()
            desk.intraday()
        elif a.cmd == "auto":
            desk.auto()
        else:
            desk.run(a.slot, force=a.force)
    except Exception:
        # Keep the error in the journal (it's committed below) so it can be read without the run logs.
        import traceback
        tb = traceback.format_exc()
        try:
            desk.j.set("last_error", json.dumps({"at": now_et().isoformat(timespec="seconds"), "trace": tb[-3000:]}))
        except Exception:
            pass
        raise
    finally:
        desk.mark_changes()
    return 0


if __name__ == "__main__":
    sys.exit(main())
