"""Shadow test, started Dec 28 2026: SPY/QQQ ORB spread entries on 5-minute closes vs 1-minute closes.

The bot trades on 5-minute closes. The backtest on 19 days of 1-minute history came out about even
(1-minute entries got in earlier on two QQQ trades but also took two fake-outs that lost), so both
versions are tracked here on live quotes, with no orders, until there is enough to decide.

Both versions use the same rules as the live spread (same filters, windows, strike pick, stops,
take-profit and 3:30 exit) and are priced the same way: the mid of the two legs, $0.02 worse than the
mid on every entry and exit. Results are in R (profit divided by the debit), for one spread, with
the take-profit selling a third.

Each shadow trade is also tagged with two checks the backtest pointed to (Dec 28: 8 of 11 losing
ORB trades broke straight into a nearby level, and most went against the opening gap), so the
dashboard can show how each rule would have done before any of them goes live:
  - gap: the opening gap in % (+ = the same way as the trade)
  - room: distance to the next level the trade runs into (Asia 00:00-03:00, London 03:00-08:00,
    pre-market 08:00-09:30 high/low, prior day high/low), in opening-range widths
Rules compared: skip against the gap; skip a level within half a range; skip when both.
"""
from __future__ import annotations

import datetime as dt
import json

from . import momentum, session, strats
from .levels import ZERO_DTE, ZERO_DTE_STOP

# version -> (bar minutes, daily trend average in days). "5d" is the live entry with a faster daily
# trend check (5-day average instead of 20): in the Dec 31 replay of 50 days it took 44 trades for
# +15.4R vs 36 for +13.7R, positive in both halves, and caught Dec 30's QQQ drop.
VARIANTS = {"5m": (5, 20), "1m": (1, 20), "5d": (5, 5)}
VARIANT_START = {"5d": "2027-01-02"}   # added midday Dec 31: start on a clean day
VARIANT_LABEL = {"5m": "5-minute", "1m": "1-minute", "5d": "5-minute, 5-day trend"}
FILL = 0.02
# Went live at 10:20 AM on Dec 28, after that day's SPY entry, so the comparison starts the next day.
START = "2026-12-29"

SCHEMA = """
create table if not exists shadow (
  id integer primary key autoincrement,
  day text not null, ticker text not null, variant text not null,
  direction text, entry_at text, underlying real, long_occ text, short_occ text,
  width real, entry real, stop real, stage integer default 0, banked real default 0,
  left real default 1, peak real, status text default 'open', exit_at text, r real, why text,
  gap real, room real, levels text,
  unique(day, ticker, variant)
)"""

RULES = {
    "all": ("Every entry", lambda t: True),
    "gap": ("Skip against the opening gap", lambda t: t["gap"] is None or t["gap"] >= 0),
    "level": ("Skip a level within half a range", lambda t: t["room"] is None or t["room"] >= 0.5),
    "both": ("Skip when both are true", lambda t: not (t["gap"] is not None and t["gap"] < 0
                                                     and t["room"] is not None and t["room"] < 0.5)),
}


def _db(j):
    j.db.execute(SCHEMA)
    have = {r[1] for r in j.db.execute("pragma table_info(shadow)")}
    for col in ("gap real", "room real", "levels text"):
        if col.split()[0] not in have:
            j.db.execute(f"alter table shadow add column {col}")
    return j.db


def _levels(desk, tk, day):
    """Asia, London and pre-market high/low from today's overnight bars, plus the prior day's
    high/low and close (cached for the day)."""
    key = f"shadow_levels:{day}:{tk}"
    got = desk.j.get(key)
    if got:
        return json.loads(got)
    bars = desk.md.timesales(tk, f"{day} 00:00", f"{day} 09:29", interval="5min", session="all")
    out = {}
    for name, a, b in (("asia", "00:00", "03:00"), ("london", "03:00", "08:00"), ("pre", "08:00", "09:30")):
        xs = [x for x in bars if a <= str(x["time"])[11:16] < b]
        if xs:
            out[name + "_high"] = max(x["high"] for x in xs)
            out[name + "_low"] = min(x["low"] for x in xs)
    prior = [r for r in (desk.md.daily_history(tk, days=10) or []) if str(r.get("date")) < day]
    if prior:
        p = prior[-1]
        out.update(prev_high=float(p["high"]), prev_low=float(p["low"]), prev_close=float(p["close"]))
    if bars or prior:
        desk.j.set(key, json.dumps(out))
    return out


def _tags(lv, bars_today, price, bull):
    """(gap % with the trade, room to the next level in range widths)."""
    from . import momentum
    hi, lo, _, _ = momentum.opening_range(bars_today)
    gap = room = None
    if bars_today and lv.get("prev_close"):
        o = float(bars_today[0]["open"])
        gap = round((o / lv["prev_close"] - 1) * 100 * (1 if bull else -1), 3)
    if hi is not None and hi > lo:
        ahead = [v for k, v in lv.items() if k != "prev_close" and (v > price if bull else v < price)]
        room = round(min(abs(v - price) for v in ahead) / (hi - lo), 3) if ahead else 9.0
    return gap, room


def _inputs(desk, tk, now, day):
    key = f"orb_daily3:{day}:{tk}"
    cached = desk.j.get(key)
    if cached is None:
        hist = desk.md.daily_history(tk, days=60)
        dc, da = strats.daily_numbers(hist, day)
        closes = [float(b["close"]) for b in hist if str(b.get("date", ""))[:10] < day]
        da5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else None
        desk.j.set(key, json.dumps([dc, da, da5]))
    else:
        dc, da, da5 = json.loads(cached)
    start = (now - dt.timedelta(days=6)).strftime("%Y-%m-%d") + " 09:30"
    b15 = desk.md.timesales(tk, start, f"{day} {now:%H:%M}", interval="15min")
    mc, me = strats.m15_numbers(b15, now)
    return {"up": None if dc is None else dc > da, "up5": None if dc is None or da5 is None else dc > da5,
            "m15": None if mc is None else mc > me,
            "ctx": {"daily_close": dc, "daily_avg": da, "m15_close": mc, "m15_ema": me},
            "price": desk.price(tk)}


def _mid(q):
    try:
        b, a = float(q.get("bid") or 0), float(q.get("ask") or 0)
    except (TypeError, ValueError):
        return None
    return (a + b) / 2 if a > 0 else None


def _mark(db, desk, now) -> list[str]:
    rows = db.execute("select id, ticker, variant, long_occ, short_occ, width, entry, stop, stage, banked, "
                      "left, peak from shadow where status='open'").fetchall()
    if not rows:
        return []
    syms = sorted({r[3] for r in rows} | {r[4] for r in rows})
    q = desk.md.quotes_bulk(syms) or {}
    t_exit = session.at(15, 30)
    late = (now.hour, now.minute) >= t_exit
    out = []
    for (i, tk, var, lo, sh, width, entry, stop, stage, banked, left, peak) in rows:
        ml, ms = _mid(q.get(lo) or {}), _mid(q.get(sh) or {})
        if ml is None or ms is None:
            continue
        val = max(0.0, ml - ms) - FILL
        g = (val - entry) / entry
        peak = g if peak is None else max(peak, g)
        why = None
        if stage == 0 and g >= 1.0:               # take-profit: a third at +100%, stop to breakeven
            banked += left / 3 * g
            left -= left / 3
            stage, stop = 1, 0.0
        cap = 0.95 * (width - entry) / entry
        if g <= stop:
            why = "stop" if stage == 0 else "breakeven stop"
        elif g >= cap:
            why = "95% of max"
        elif late:
            why = "3:30 exit"
        if why:
            r = round(banked + left * g, 3)
            db.execute("update shadow set status='closed', exit_at=?, r=?, why=?, peak=?, stage=?, banked=?, "
                       "left=0, stop=? where id=?",
                       (now.isoformat(timespec="minutes"), r, why, round(peak, 3), stage, banked, stop, i))
        else:
            db.execute("update shadow set peak=?, stage=?, banked=?, left=?, stop=? where id=?",
                       (round(peak, 3), stage, banked, left, stop, i))
    db.commit()
    return out


def _enter(db, desk, now, day):
    if not (strats.ZDTE_WINDOW[0] <= (now.hour, now.minute) <= strats.ZDTE_WINDOW[1]):
        return
    for tk in strats.ZDTE_TICKERS:
        w = strats.zdte_window(tk)
        if not (w[0] <= (now.hour, now.minute) <= w[1]):
            continue
        have = {r[0] for r in db.execute("select variant from shadow where day=? and ticker=?", (day, tk))}
        todo = [v for v in VARIANTS if v not in have and day >= VARIANT_START.get(v, START)]
        if not todo or day not in (desk.md.expirations(tk) or []):
            continue
        inp = _inputs(desk, tk, now, day)
        chain = None
        fetched = {}
        for var in todo:
            n, avg = VARIANTS[var]
            if n not in fetched:
                fetched[n] = desk.md.timesales(tk, f"{day} 09:30", f"{day} {now:%H:%M}",
                                               interval="5min" if n == 5 else "1min")
            bars = fetched[n]
            up = inp["up"] if avg == 20 else inp["up5"]
            if chain is None:
                hi, lo, vwap, done = momentum.opening_range(bars)
                if hi is None:
                    continue
                chain = desk.md.chain(tk, day)
            t, why = strats.build_zerodte(tk, inp["price"], bars, up, inp["m15"], chain, day, 10_000, now,
                                          ctx=inp["ctx"], bar_minutes=n)
            if not t:
                continue
            entry = round(t["price"] + FILL, 2)
            stop = -ZERO_DTE_STOP.get(tk, ZERO_DTE["stop_pct_of_debit"])
            bull = t["direction"] == "bullish"
            try:
                lv = _levels(desk, tk, day)
                gap, room = _tags(lv, bars, inp["price"], bull)
            except Exception as e:           # the tags are extra: a missing pull never blocks the entry
                print(f"Shadow levels skipped: {e}")
                lv, gap, room = {}, None, None
            db.execute("insert or ignore into shadow (day, ticker, variant, direction, entry_at, underlying, "
                       "long_occ, short_occ, width, entry, stop, peak, gap, room, levels) "
                       "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (day, tk, var, t["direction"], now.isoformat(timespec="minutes"), inp["price"],
                        t["order_legs"][0]["occ"], t["order_legs"][1]["occ"], t["width"], entry, stop, 0.0,
                        gap, room, json.dumps(lv)))
    db.commit()


def tick(desk, now) -> list[str]:
    """One step each run in market hours: mark open shadow trades, then look for new entries.
    Returns a Telegram line once a day after the 3:30 exits. Never places an order."""
    day = now.date().isoformat()
    if day < START or (now.hour, now.minute) < (9, 31) or (now.hour, now.minute) > (16, 0):
        return []
    db = _db(desk.j)
    out = _mark(db, desk, now)
    _enter(db, desk, now, day)
    if (now.hour, now.minute) >= session.at(15, 31) and desk.j.alert_once(f"shadow_report:{day}"):
        line = report_line(db, day)
        if line:
            out.append(line)
    return out


def summary(j) -> dict:
    """Totals per version for the dashboard and the weekly journal."""
    db = _db(j)
    rows = db.execute("select day, ticker, variant, direction, entry_at, entry, status, r, why, peak, gap, room "
                      "from shadow order by day desc, ticker, variant").fetchall()
    keys = ("day", "ticker", "variant", "direction", "entry_at", "entry", "status", "r", "why", "peak", "gap", "room")
    trades = [dict(zip(keys, r)) for r in rows]

    def agg(ts):
        rs = [t["r"] for t in ts if t["status"] == "closed"]
        return {"trades": len(rs), "wins": sum(1 for x in rs if x > 0), "total_r": round(sum(rs), 2),
                "avg_r": round(sum(rs) / len(rs), 3) if rs else None}
    tot = {v: agg([t for t in trades if t["variant"] == v]) for v in VARIANTS}
    rules = [{"rule": k, "label": lab, **{v: agg([t for t in trades if t["variant"] == v and keep(t)])
                                          for v in VARIANTS}}
             for k, (lab, keep) in RULES.items()]
    for t in trades:
        t["skipped_by"] = [k for k, (_, keep) in RULES.items() if k != "all" and not keep(t)]
    return {"since": START, "variants": VARIANT_LABEL, "totals": tot, "rules": rules, "trades": trades[:60]}


def report_line(db, day) -> str | None:
    rows = db.execute("select ticker, variant, r, entry_at from shadow where day=? and status='closed' "
                      "order by ticker, variant", (day,)).fetchall()
    if not rows:
        return None
    parts = []
    for tk in ("SPY", "QQQ"):
        got = {v: (r, at) for (t, v, r, at) in rows if t == tk}
        if got:
            bits = [f"{VARIANT_LABEL[v]} {got[v][0]:+.2f}R ({got[v][1][11:16]})" if v in got else
                    f"{VARIANT_LABEL[v]} no entry" for v in VARIANTS]
            parts.append(f"{tk}: " + ", ".join(bits))
    tot = db.execute("select variant, round(sum(r), 2), count(*) from shadow where status='closed' "
                     "group by variant").fetchall()
    run = ", ".join(f"{VARIANT_LABEL.get(v, v)} {s:+.2f}R over {n}" for v, s, n in tot)
    tags = db.execute("select ticker, gap, room from shadow where day=? and variant='5m'", (day,)).fetchall()
    tag = "; ".join(f"{tk} gap {g:+.2f}%, next level {r:.2f} ranges away" for tk, g, r in tags
                    if g is not None and r is not None)
    return ("Shadow test (no orders) today: " + "; ".join(parts) + f". So far: {run}."
            + (f" Checks: {tag}." if tag else ""))
