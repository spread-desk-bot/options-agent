"""SQLite store for positions, tickets, the trade journal and small bits of state.

The database file lives in data/agent.db and is committed back to the repo after
each scheduled run, so the history survives between runs.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from dataclasses import dataclass

from .config import DB_PATH, RULES

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    structure TEXT NOT NULL,          -- bull_put, bear_call, iron_condor
    direction TEXT NOT NULL,          -- bullish, bearish, neutral
    sector TEXT NOT NULL,
    expiration TEXT NOT NULL,
    short_put REAL, long_put REAL, short_call REAL, long_call REAL,
    credit REAL NOT NULL,             -- per share, e.g. 0.32
    qty INTEGER NOT NULL DEFAULT 1,
    max_loss REAL NOT NULL,           -- dollars for the whole position
    opened_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    closed_at TEXT, close_debit REAL, realized REAL, exit_reason TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL, structure TEXT NOT NULL, direction TEXT NOT NULL, sector TEXT NOT NULL,
    expiration TEXT NOT NULL, legs TEXT NOT NULL,
    credit_mid REAL, credit_natural REAL, max_loss REAL, qty INTEGER, pop REAL,
    greeks TEXT, reason TEXT, status TEXT NOT NULL, gate TEXT
);
CREATE TABLE IF NOT EXISTS cashflows (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, amount REAL, note TEXT);
CREATE TABLE IF NOT EXISTS equity_snapshots (date TEXT PRIMARY KEY, equity REAL, realized REAL, open_pnl REAL);
CREATE TABLE IF NOT EXISTS iv_history (ticker TEXT, date TEXT, atm_iv REAL, PRIMARY KEY (ticker, date));
CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, agent TEXT, text TEXT);
"""

# Columns added after the first release. Each is added once if missing.
MIGRATIONS = {
    "positions": [("mode", "TEXT DEFAULT 'manual'"), ("open_order_id", "TEXT"), ("close_order_id", "TEXT"),
                  ("occ", "TEXT"), ("limit_price", "REAL"), ("sleeve", "TEXT DEFAULT 'credit'"), ("kind", "TEXT"),
                  ("legs_json", "TEXT"), ("entry_net", "REAL"), ("max_profit", "REAL"), ("stop_at", "REAL"),
                  ("target_at", "REAL"), ("exit_dte", "INTEGER"), ("shares", "INTEGER"), ("stop_price", "REAL"),
                  ("target_price", "REAL"), ("hold_until", "TEXT"), ("width", "REAL"),
                  ("stop_order_id", "TEXT"), ("fill_model", "TEXT"), ("tp_stage", "INTEGER"),
                  ("orig_qty", "INTEGER"), ("r_unit", "REAL"), ("peak", "REAL"), ("realized_partial", "REAL"),
                  ("ticket_id", "INTEGER")],
    "tickets": [("occ", "TEXT"), ("sleeve", "TEXT DEFAULT 'credit'"), ("data", "TEXT")],
}
ACTIVE = ("pending", "open", "closing")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class Position:
    id: int
    ticker: str
    structure: str
    direction: str
    sector: str
    expiration: str
    short_put: float | None
    long_put: float | None
    short_call: float | None
    long_call: float | None
    credit: float
    qty: int
    max_loss: float
    opened_at: str
    status: str
    closed_at: str | None = None
    close_debit: float | None = None
    realized: float | None = None
    exit_reason: str | None = None
    notes: str | None = None
    mode: str | None = "manual"
    open_order_id: str | None = None
    close_order_id: str | None = None
    occ: str | None = None
    limit_price: float | None = None
    sleeve: str | None = "credit"
    kind: str | None = None
    legs_json: str | None = None
    entry_net: float | None = None
    max_profit: float | None = None
    stop_at: float | None = None
    target_at: float | None = None
    exit_dte: int | None = None
    shares: int | None = None
    stop_price: float | None = None
    target_price: float | None = None
    hold_until: str | None = None
    width: float | None = None
    stop_order_id: str | None = None
    fill_model: str | None = None   # "live": fills priced off live quotes; None/"sandbox": the sandbox's own fill
    tp_stage: int | None = None      # scaled exits: how many take-profit stages have hit (see ladder.py)
    orig_qty: int | None = None      # size at entry (shares for stocks, contracts for options)
    r_unit: float | None = None      # initial risk per share or per contract
    peak: float | None = None        # best price (stocks) or best P&L per contract (options) so far
    realized_partial: float | None = None  # P&L already banked by partial sells
    ticket_id: int | None = None     # the ticket (setup, checks, prices) that opened it

    @property
    def order_legs(self) -> list[dict]:
        """[{occ, type, strike, side ('long'/'short'), ratio}]. Built from old columns for early credit spreads."""
        if self.legs_json:
            return json.loads(self.legs_json)
        occ = self.legs_occ
        out = []
        for key, strike in (("long_put", self.long_put), ("short_put", self.short_put),
                            ("short_call", self.short_call), ("long_call", self.long_call)):
            if strike is not None:
                out.append({"occ": occ.get(key), "type": key.split("_")[1], "strike": strike,
                            "side": key.split("_")[0], "ratio": 1})
        return out

    @property
    def legs_occ(self) -> dict:
        return json.loads(self.occ) if self.occ else {}

    @property
    def dte(self) -> int:
        return (dt.date.fromisoformat(self.expiration) - dt.date.today()).days

    def label(self) -> str:
        legs = self.order_legs
        ks = lambda side=None: [f"{x['strike']:g}" for x in legs if side is None or x["side"] == side]  # noqa: E731
        if self.structure == "stock":
            return f"{self.ticker} x{self.shares or self.qty} shares"
        if self.structure in ("long_call", "long_put"):
            return f"{self.ticker} {ks()[0]} {self.structure.split('_')[1]}"
        if self.structure == "butterfly":
            strikes = sorted({x["strike"] for x in legs})
            t = legs[0]["type"] if legs else "call"
            return f"{self.ticker} {'/'.join(f'{k:g}' for k in strikes)} {t} fly"
        if self.structure == "bull_call":
            return f"{self.ticker} {ks('long')[0]}/{ks('short')[0]} bull call"
        if self.structure == "bear_put":
            return f"{self.ticker} {ks('long')[0]}/{ks('short')[0]} bear put"
        return self._credit_label()

    def _credit_label(self) -> str:
        if self.structure == "bull_put":
            return f"{self.ticker} {self.short_put:g}/{self.long_put:g} bull put"
        if self.structure == "bear_call":
            return f"{self.ticker} {self.short_call:g}/{self.long_call:g} bear call"
        return (f"{self.ticker} {self.long_put:g}/{self.short_put:g}/"
                f"{self.short_call:g}/{self.long_call:g} iron condor")


class Journal:
    def __init__(self, path: str = DB_PATH):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        # The journal is public: never keep the broker account number in it.
        self.db.execute("DELETE FROM kv WHERE key='tradier_account'")
        self.db.commit()

    # key/value state
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        if self.get(key) == value:
            return  # unchanged: no write, so quiet runs don't touch the journal file
        self.db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))
        self.db.commit()

    # alerts dedupe
    def alert_once(self, key: str) -> bool:
        """True the first time a key is seen, False after that."""
        try:
            self.db.execute("INSERT INTO alerts(key,at) VALUES(?,?)", (key, now_iso()))
            self.db.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    # positions
    def open_positions(self) -> list[Position]:
        """Everything that uses a slot: working entry orders, open spreads and spreads being closed."""
        rows = self.db.execute("SELECT * FROM positions WHERE status IN ('pending','open','closing') "
                               "ORDER BY id").fetchall()
        return [Position(**dict(r)) for r in rows]

    def positions_with_status(self, *statuses: str) -> list[Position]:
        q = ",".join("?" for _ in statuses)
        rows = self.db.execute(f"SELECT * FROM positions WHERE status IN ({q}) ORDER BY id", statuses).fetchall()
        return [Position(**dict(r)) for r in rows]

    def update_position(self, pid: int, **kw) -> None:
        sets = ",".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE positions SET {sets} WHERE id=?", (*kw.values(), pid))
        self.db.commit()

    def position(self, pid: int) -> Position:
        return Position(**dict(self.db.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()))

    def closed_positions(self) -> list[Position]:
        rows = self.db.execute("SELECT * FROM positions WHERE status='closed' ORDER BY closed_at DESC").fetchall()
        return [Position(**dict(r)) for r in rows]

    def add_position(self, **kw) -> int:
        kw.setdefault("opened_at", now_iso())
        cols = ",".join(kw)
        q = ",".join("?" for _ in kw)
        cur = self.db.execute(f"INSERT INTO positions({cols}) VALUES({q})", tuple(kw.values()))
        self.db.commit()
        return cur.lastrowid

    def partial_close(self, pid: int, qty: int, realized: float, fields: dict) -> float:
        """Bank a partial sale: the size shrinks, the P&L is kept, other fields (stop etc.) updated."""
        p = self.db.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        banked = round((p["realized_partial"] or 0) + realized, 2)
        upd = dict(fields, realized_partial=banked)
        if p["structure"] == "stock":
            left = (p["shares"] or p["qty"]) - qty
            upd.update(shares=left, qty=left)
        else:
            left, n = p["qty"] - qty, p["qty"]
            upd["qty"] = left
            for k in ("max_loss", "max_profit", "target_at"):
                if p[k] is not None and k not in fields:
                    upd[k] = round(p[k] / n * left, 2)
        self.update_position(pid, **upd)
        return round(realized, 2)

    def close_generic(self, pid: int, realized: float, close_price: float, reason: str) -> float:
        row = self.db.execute("SELECT realized_partial FROM positions WHERE id=?", (pid,)).fetchone()
        realized = realized + ((row["realized_partial"] or 0) if row else 0)
        self.db.execute("UPDATE positions SET status='closed', closed_at=?, close_debit=?, realized=?, exit_reason=? "
                        "WHERE id=?", (now_iso(), close_price, round(realized, 2), reason, pid))
        self.db.commit()
        return round(realized, 2)

    def close_position(self, pid: int, debit: float, reason: str = "manual") -> float:
        p = self.db.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        realized = round((p["credit"] - debit) * 100 * p["qty"], 2)
        self.db.execute("UPDATE positions SET status='closed', closed_at=?, close_debit=?, realized=?, exit_reason=? "
                        "WHERE id=?", (now_iso(), debit, realized, reason, pid))
        self.db.commit()
        return realized

    # tickets
    def add_ticket(self, t: dict, status: str, gate: list) -> int:
        cur = self.db.execute(
            "INSERT INTO tickets(created_at,ticker,structure,direction,sector,expiration,legs,credit_mid,"
            "credit_natural,max_loss,qty,pop,greeks,reason,status,gate,occ,sleeve,data) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), t["ticker"], t["structure"], t["direction"], t["sector"], t.get("expiration") or "",
             json.dumps(t.get("legs") or {}), t.get("credit_mid", t.get("price")), t.get("credit_natural"),
             t["max_loss"], t.get("qty"), t.get("pop"), json.dumps(t.get("greeks") or {}), t.get("reason", ""),
             status, json.dumps(gate), json.dumps(t.get("occ") or {}), t.get("sleeve", "credit"),
             json.dumps(t, default=str)))
        self.db.commit()
        return cur.lastrowid

    def recent_tickets(self, hours: int = 24, statuses: tuple = ("proposed",)) -> list[dict]:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
        q = ",".join("?" for _ in statuses)
        rows = self.db.execute(f"SELECT * FROM tickets WHERE created_at >= ? AND status IN ({q}) ORDER BY id",
                               (since, *statuses)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            full = json.loads(d["data"]) if d.get("data") else {}
            d["legs"] = json.loads(d["legs"])
            d["occ"] = json.loads(d["occ"]) if d.get("occ") else {}
            d.update({k: v for k, v in full.items() if k not in ("status",)})
            d["sleeve"] = d.get("sleeve") or "credit"
            out.append(d)
        return out

    def set_ticket_status(self, tid: int, status: str) -> None:
        self.db.execute("UPDATE tickets SET status=? WHERE id=?", (status, tid))
        self.db.commit()

    # activity feed (shown on the website)
    def event(self, agent: str, text: str) -> None:
        self.db.execute("INSERT INTO events(at,agent,text) VALUES(?,?,?)", (now_iso(), agent, text))
        self.db.commit()

    def ticket_for(self, p) -> dict | None:
        """The ticket behind a position: its own link, or for older positions the closest earlier
        ticket on the same ticker and structure."""
        r = None
        if p.ticket_id:
            r = self.db.execute("SELECT * FROM tickets WHERE id=?", (p.ticket_id,)).fetchone()
        if r is None and p.opened_at:
            r = self.db.execute("SELECT * FROM tickets WHERE ticker=? AND structure=? AND created_at<=? "
                                "ORDER BY created_at DESC LIMIT 1", (p.ticker, p.structure, p.opened_at)).fetchone()
        if r is None:
            return None
        d = json.loads(r["data"]) if r["data"] else {}
        d.pop("order_legs", None)
        d["gate"] = json.loads(r["gate"] or "[]")
        d["ticket_created_at"] = r["created_at"]
        d["ticket_status"] = r["status"]
        return d

    def events_for(self, p, n: int = 30) -> list[dict]:
        """Journal lines about one position, from a minute before it opened to a minute after it closed."""
        import datetime as _dt
        def shift(iso, mins):
            try:
                return (_dt.datetime.fromisoformat(iso) + _dt.timedelta(minutes=mins)).isoformat()
            except (TypeError, ValueError):
                return iso
        start = shift(p.opened_at, -2) or "0"
        end = shift(p.closed_at, 2) if p.closed_at else "9999"
        rows = self.db.execute("SELECT at,agent,text FROM events WHERE text LIKE ? AND at>=? AND at<=? "
                               "ORDER BY id DESC LIMIT ?", (f"%{p.ticker}%", start, end, n)).fetchall()
        return [dict(r) for r in rows]

    def events(self, n: int = 25) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT at,agent,text FROM events ORDER BY id DESC LIMIT ?", (n,))]

    def latest_ticket(self, ticker: str) -> dict | None:
        r = self.db.execute("SELECT * FROM tickets WHERE ticker=? ORDER BY id DESC LIMIT 1", (ticker,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["legs"] = json.loads(d["legs"])
        return d

    # money
    def add_cashflow(self, amount: float, note: str) -> None:
        self.db.execute("INSERT INTO cashflows(at,amount,note) VALUES(?,?,?)", (now_iso(), amount, note))
        self.db.commit()

    def deposits(self) -> float:
        return float(self.db.execute("SELECT COALESCE(SUM(amount),0) FROM cashflows").fetchone()[0])

    def realized_total(self) -> float:
        closed = self.db.execute("SELECT COALESCE(SUM(realized),0) FROM positions WHERE status='closed'").fetchone()[0]
        banked = self.db.execute("SELECT COALESCE(SUM(realized_partial),0) FROM positions "
                                 "WHERE status IN ('open','closing')").fetchone()[0]
        return float(closed) + float(banked)

    def book_equity(self) -> float:
        """Starting capital + deposits + realized P&L. Used for sizing (ignores open P&L)."""
        return round(RULES.starting_capital + self.deposits() + self.realized_total(), 2)

    def snapshot_equity(self, open_pnl: float) -> None:
        today = dt.date.today().isoformat()
        eq = self.book_equity() + open_pnl
        self.db.execute("INSERT INTO equity_snapshots(date,equity,realized,open_pnl) VALUES(?,?,?,?) "
                        "ON CONFLICT(date) DO UPDATE SET equity=excluded.equity, realized=excluded.realized, "
                        "open_pnl=excluded.open_pnl", (today, eq, self.realized_total(), open_pnl))
        self.db.commit()

    def equity_curve(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM equity_snapshots ORDER BY date")]

    # IV history
    def record_iv(self, ticker: str, atm_iv: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO iv_history(ticker,date,atm_iv) VALUES(?,?,?)",
                        (ticker, dt.date.today().isoformat(), atm_iv))
        self.db.commit()

    def iv_series(self, ticker: str, days: int = 252) -> list[float]:
        rows = self.db.execute("SELECT atm_iv FROM iv_history WHERE ticker=? ORDER BY date DESC LIMIT ?",
                               (ticker, days)).fetchall()
        return [r[0] for r in rows][::-1]

    # stats
    def stats(self, sleeve: str | None = None) -> dict:
        # Only trades priced off live quotes count. Earlier ones used the sandbox's own fills, which
        # come from 15-minute-old prices and made breakouts look better (and credits worse) than real.
        mine = [p for p in self.closed_positions() if sleeve is None or (p.sleeve or "credit") == sleeve]
        closed = [p for p in mine if p.mode != "paper" or p.fill_model in ("live", "repriced")]
        excluded = len(mine) - len(closed)
        wins = [p.realized for p in closed if (p.realized or 0) > 0]
        losses = [p.realized for p in closed if (p.realized or 0) <= 0]
        n = len(closed)
        avg_win = round(sum(wins) / len(wins), 2) if wins else None
        avg_loss = round(sum(losses) / len(losses), 2) if losses else None
        # Win rate needed to break even with this sleeve's actual average win and loss.
        need = (round(100 * abs(avg_loss) / (avg_win + abs(avg_loss)), 1)
                if avg_win and avg_loss else None)
        gross_loss = abs(sum(losses))
        slip = self.slippage(sleeve)
        return {
            "trades": n,
            "win_rate": round(100 * len(wins) / n, 1) if n else None,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "expectancy": round(sum(p.realized or 0 for p in closed) / n, 2) if n else None,
            "breakeven_win_rate": need,
            "profit_factor": round(sum(wins) / gross_loss, 2) if wins and gross_loss else None,
            "total": round(sum(p.realized or 0 for p in closed), 2),
            "slippage_avg": slip["avg"], "slippage_total": slip["total"], "fills": slip["fills"],
            "excluded": excluded,
        }

    def slippage(self, sleeve: str | None = None) -> dict:
        """Dollars lost (positive) or gained (negative) between the planned limit and the actual entry fill."""
        rows = self.db.execute("SELECT * FROM positions WHERE status IN ('open','closing','closed') "
                               "AND limit_price IS NOT NULL").fetchall()
        costs = []
        for r in rows:
            p = Position(**dict(r))
            if sleeve is not None and (p.sleeve or "credit") != sleeve:
                continue
            if p.credit is None or p.limit_price is None or (p.mode == "paper" and p.fill_model not in ("live", "repriced")):
                continue
            per = p.limit_price - p.credit if (p.kind or "credit") == "credit" else p.credit - p.limit_price
            units = (p.shares or p.qty) if p.structure == "stock" else 100 * p.qty
            costs.append(per * units)
        return {"fills": len(costs), "total": round(sum(costs), 2) if costs else None,
                "avg": round(sum(costs) / len(costs), 2) if costs else None}
