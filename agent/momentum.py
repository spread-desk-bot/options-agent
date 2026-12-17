"""Momentum stock sleeve: catch low-priced listed stocks early in the move.

Universe: every exchange-listed US common stock (Finnhub symbol list, refreshed weekly).

1. After the close: a volume sweep finds the day's strongest closers (big volume, closed
   near the high). They're saved for tomorrow's watchlist. Nothing is bought off this.
2. 8:30 AM: the watchlist is built from those closers.
3. During the day: today's gappers (open 4%+ over yesterday's close on real volume) join the list.
   From 9:30 to 10:00 each name's opening range forms. After 10:00 a ticket is built only on a
   clean break above the opening-range high, above VWAP, with volume running hot and the price
   no more than 3% past the break.

Every ticket has a stop under the opening-range low (4% to 10% risk), a resting stop order
at the broker and scaled take-profits. Entries 10:00 to 11:30 AM only; nothing is held overnight.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from statistics import mean

import requests

from .config import LIQ, SLEEVES
from . import ta as TA

MOMENTUM_MIN_TA = 3       # bullish points needed (no 200-day or SPY comparison on 60 days of data)
MOMENTUM_MAX_RSI = 80     # past this it's a blow-off, not a setup

PRICE_RANGE = (1.0, 5.0)
DAY_CHANGE_RANGE = (5.0, 40.0)     # % up on the day
MIN_CLOSE_LOCATION = 0.60          # close in the top 40% of the day's range
STOP_RANGE = (0.04, 0.10)          # stop sits 4% to 10% under entry
HOLD_DAYS = 7
WATCH_PRICE = (1.0, 10.0)
GAP_MIN_PCT = 4.0
BREAKOUT_MAX_EXT = 0.03            # no more than 3% past the range high
MIN_VOLUME_PACE = 2.0              # today's volume vs a normal day at this time of day
MIN_EARLY_DOLLAR_VOLUME = 1_000_000
OR_END = (10, 0)
LAST_ENTRY = (11, 30)      # afternoon breakouts in cheap stocks fade too often
MAX_LIVE_NAMES = 10
LAST_WATCH_ROWS: dict = {}   # latest watchlist table for the website (kept out of the journal)
LISTED = {"XNAS", "XNYS", "XASE", "ARCX", "BATS", "XNGS", "XNCM", "XNMS", "IEXG"}
TOP_N = 8


def universe(journal, finnhub_key: str) -> list[str]:
    cached = journal.get("universe")
    if cached:
        data = json.loads(cached)
        if dt.date.fromisoformat(data["date"]) > dt.date.today() - dt.timedelta(days=7):
            return data["symbols"]
    if not finnhub_key:
        return json.loads(cached)["symbols"] if cached else []
    r = requests.get("https://finnhub.io/api/v1/stock/symbol", params={"exchange": "US"},
                     headers={"X-Finnhub-Token": finnhub_key}, timeout=60)
    r.raise_for_status()
    syms = sorted({x["symbol"] for x in r.json()
                   if x.get("type") == "Common Stock" and x.get("mic") in LISTED
                   and x.get("symbol") and x["symbol"].isalpha()})
    journal.set("universe", json.dumps({"date": dt.date.today().isoformat(), "symbols": syms}))
    return syms


def _f(q, k):
    try:
        return float(q.get(k) or 0)
    except (TypeError, ValueError):
        return 0.0


def screen_quote(q: dict) -> tuple[bool, str, dict]:
    """First pass on a quote alone. Returns (passed, reason, numbers)."""
    last, vol, avg = _f(q, "last"), _f(q, "volume"), _f(q, "average_volume")
    hi, lo, bid, ask = _f(q, "high"), _f(q, "low"), _f(q, "bid"), _f(q, "ask")
    chg = _f(q, "change_percentage")
    nums = {"ticker": q.get("symbol"), "last": last, "volume": vol, "rel_volume": round(vol / avg, 1) if avg else None,
            "dollar_volume": round(last * vol), "change_pct": chg, "low": lo, "high": hi,
            "spread_pct": round(100 * (ask - bid) / last, 2) if last and bid > 0 and ask > 0 else None}
    if not (PRICE_RANGE[0] <= last <= PRICE_RANGE[1]):
        return False, "price", nums
    if not avg or vol / avg < LIQ.min_rel_volume_momentum:
        return False, "Volume spike under 3x", nums
    if last * vol < LIQ.momentum_min_dollar_volume:
        return False, "Under $5M traded", nums
    if not (DAY_CHANGE_RANGE[0] <= chg <= DAY_CHANGE_RANGE[1]):
        return False, f"Day change {chg:.0f}% outside 5% to 40%", nums
    if hi > lo and (last - lo) / (hi - lo) < MIN_CLOSE_LOCATION:
        return False, "Faded off the highs", nums
    if bid <= 0 or ask <= 0 or (ask - bid) / last > LIQ.momentum_max_stock_spread_pct:
        return False, "Stock bid/ask too wide", nums
    return True, "Passed the volume screen", nums


def build_ticket(nums: dict, bars: list[dict], equity: float, earnings: str | None,
                 today: dt.date | None = None) -> tuple[dict | None, str]:
    today = today or dt.date.today()
    closes = [float(b["close"]) for b in bars]
    if len(closes) < 21:
        return None, "Not enough history"
    if closes[-1] < mean(closes[-20:]):
        return None, "Below its 20-day average"
    if len(closes) >= 6 and closes[-1] / closes[-6] > 2.0:
        return None, "Already doubled this week"
    hold_until = (today + dt.timedelta(days=HOLD_DAYS)).isoformat()
    if earnings is None:
        return None, "Earnings date unknown"
    if earnings != "none" and earnings <= hold_until:
        return None, f"Earnings {earnings} inside the hold window"
    tech = TA.analyze(bars, None, nums.get("rel_volume"))
    if tech["bull"] < MOMENTUM_MIN_TA:
        return None, f"Technicals {tech['bull']} bullish pts, needs {MOMENTUM_MIN_TA}"
    if tech["rsi"] is not None and tech["rsi"] > MOMENTUM_MAX_RSI:
        return None, f"RSI {tech['rsi']:.0f}, too extended to chase"
    entry = round(nums["last"] * 1.01, 2)  # limit a hair above the last price
    stop = min(max(nums["low"], entry * (1 - STOP_RANGE[1])), entry * (1 - STOP_RANGE[0]))
    stop = round(stop, 2)
    risk_per_share = entry - stop
    cfg = SLEEVES["momentum"]
    shares = math.floor(min(cfg["risk_pct"] * equity / risk_per_share, cfg["max_position_pct"] * equity / entry))
    if shares < 1:
        return None, "Position size rounds to zero"
    target = round(entry + 2 * risk_per_share, 2)
    max_loss = round(risk_per_share * shares, 2)
    return {
        "sleeve": "momentum", "kind": "stock", "structure": "stock", "ticker": nums["ticker"],
        "sector": nums["ticker"], "direction": "bullish", "expiration": hold_until, "hold_until": hold_until,
        "dte": HOLD_DAYS, "price": entry, "shares": shares, "qty": shares, "stop_price": stop,
        "target_price": target, "max_loss": max_loss, "max_profit": round((target - entry) * shares, 2),
        "stop_at": -max_loss, "target_at": round((target - entry) * shares, 2), "exit_dte": None,
        "pop": None, "earnings": earnings, "rel_volume": nums["rel_volume"], "liquidity_ok": True,
        "technicals": TA.summary(tech, "bullish"), "ta_score": tech["bull"],
        "liquidity": (f"{nums['rel_volume']}x normal volume, ${nums['dollar_volume'] / 1e6:.1f}M traded, "
                      f"stock bid/ask {nums['spread_pct']}%"),
        "reason": (f"Up {nums['change_pct']:.0f}% on {nums['rel_volume']}x volume, closed near the high and above "
                   f"its 20-day average. Stop {stop:.2f} ({100 * risk_per_share / entry:.0f}% risk), target "
                   f"{target:.2f} (2R), out by {hold_until}."),
    }, "ok"


def scan(md, journal, finnhub_key: str, equity: float, earnings_for, mode: str = "close",
         now: dt.datetime | None = None) -> tuple[list[dict], list[dict]]:
    """Returns (rows for the website, tickets). earnings_for(symbol) -> ISO date, 'none' or None.
    mode="close": sweep and save the strongest closers for tomorrow's watchlist, no tickets.
    mode="live": sweep for the website, then look for opening-range breakouts on the watchlist."""
    syms = universe(journal, finnhub_key)
    if not syms:
        return [], []
    quotes = md.quotes_bulk(syms)
    if mode == "live":
        rows = _sweep_rows(quotes, md, equity, earnings_for)
        journal.set("momentum_swept", json.dumps({"symbols": len(syms), "quoted": len(quotes),
                                                  "spikes": sum(1 for r in rows)}))
        tickets = breakouts(md, journal, quotes, equity, earnings_for, now)
        return rows, tickets
    passed = []
    for q in quotes.values():
        if (q.get("type") or "stock") != "stock":
            continue
        ok, why, nums = screen_quote(q)
        if ok:
            passed.append(nums)
    passed.sort(key=lambda n: -(n["rel_volume"] or 0))
    rows, tickets = [], []
    for nums in passed[:TOP_N]:
        try:
            bars = md.daily_history(nums["ticker"], days=60)
            t, why = build_ticket(nums, bars, equity, earnings_for(nums["ticker"]))
        except Exception as e:
            t, why = None, f"Data error: {str(e)[:60]}"
        rows.append({**nums, "status": "ready" if t else "watch",
                     "note": "Strong close, on tomorrow's watchlist" if t else why})
        if t:
            tickets.append(t)
    journal.set("momentum_swept", json.dumps({"symbols": len(syms), "quoted": len(quotes), "spikes": len(passed)}))
    # Strongest closers feed tomorrow's watchlist; nothing is bought off the close.
    journal.set("mom_closers", json.dumps({"date": dt.date.today().isoformat(),
                                           "names": [{"ticker": t["ticker"], "why": t["reason"][:80]}
                                                     for t in tickets]}))
    return rows, []


def revalidate(md, t: dict, equity: float) -> tuple[dict | None, str]:
    """At entry time: skip if the stock ran away or broke the stop since the scan."""
    q = md.quotes([t["ticker"]]).get(t["ticker"]) or {}
    last = _f(q, "last")
    if not last:
        return None, "No quote"
    if last <= t["stop_price"]:
        return None, f"Already under the {t['stop_price']:.2f} stop"
    if last > t["price"] * 1.03:
        return None, f"Ran {100 * (last / t['price'] - 1):.0f}% past the entry, not chasing"
    fresh = dict(t)
    fresh["price"] = round(min(last * 1.005, t["price"] * 1.02), 2)
    risk = fresh["price"] - t["stop_price"]
    cfg = SLEEVES["momentum"]
    shares = math.floor(min(cfg["risk_pct"] * equity / risk, cfg["max_position_pct"] * equity / fresh["price"]))
    if shares < 1:
        return None, "Position size rounds to zero"
    fresh.update(shares=shares, qty=shares, max_loss=round(risk * shares, 2), stop_at=-round(risk * shares, 2),
                 target_at=round((t["target_price"] - fresh["price"]) * shares, 2))
    return fresh, "ok"



# ---------------- watchlist and opening-range breakouts ----------------
def _sweep_rows(quotes: dict, md, equity, earnings_for) -> list[dict]:
    """Volume-spike table for the website during the day (display only)."""
    out = []
    for q in quotes.values():
        if (q.get("type") or "stock") != "stock":
            continue
        ok, why, nums = screen_quote(q)
        if ok:
            out.append({**nums, "status": "watch", "note": "Volume spike; trades only on a range breakout"})
    out.sort(key=lambda n: -(n["rel_volume"] or 0))
    return out[:TOP_N]


def build_watchlist(journal, today: dt.date | None = None) -> list[dict]:
    """8:30 AM: yesterday's strongest closers. Gappers join once the market opens."""
    today = today or dt.date.today()
    raw = journal.get("mom_closers")
    names = []
    if raw:
        data = json.loads(raw)
        if dt.date.fromisoformat(data["date"]) >= today - dt.timedelta(days=4):
            names = [{"ticker": n["ticker"], "source": "Strong close yesterday: " + n.get("why", "")}
                     for n in data.get("names", [])]
    journal.set(f"mom_watch:{today.isoformat()}", json.dumps(names))
    return names


def _gappers(quotes: dict) -> list[dict]:
    out = []
    for q in quotes.values():
        if (q.get("type") or "stock") != "stock":
            continue
        last, opn, prev = _f(q, "last"), _f(q, "open"), _f(q, "prevclose")
        vol, bid, ask = _f(q, "volume"), _f(q, "bid"), _f(q, "ask")
        if not (WATCH_PRICE[0] <= last <= WATCH_PRICE[1]) or not prev or not opn:
            continue
        gap = 100 * (opn / prev - 1)
        if gap < GAP_MIN_PCT or last * vol < MIN_EARLY_DOLLAR_VOLUME:
            continue
        if bid <= 0 or ask <= 0 or (ask - bid) / last > LIQ.momentum_max_stock_spread_pct:
            continue
        out.append({"ticker": q.get("symbol"), "source": f"Gapped up {gap:.0f}% at the open",
                    "dollar_volume": last * vol})
    out.sort(key=lambda r: -r["dollar_volume"])
    return out


def opening_range(bars: list[dict]) -> tuple[float | None, float | None, float | None, bool]:
    """(range high, range low, VWAP so far, range complete) from today's 5-minute bars."""
    if not bars:
        return None, None, None, False
    early = [b for b in bars if b["time"][11:16] < f"{OR_END[0]:02d}:{OR_END[1]:02d}"]
    done = len(early) >= 6 or len(bars) > len(early)
    pv = sum((b["vwap"] or (b["high"] + b["low"] + b["close"]) / 3) * b["volume"] for b in bars)
    v = sum(b["volume"] for b in bars)
    vwap = round(pv / v, 4) if v else None
    if not early:
        return None, None, vwap, False
    return max(b["high"] for b in early), min(b["low"] for b in early), vwap, done


def breakout_ticket(name: dict, q: dict, bars_5m: list[dict], daily, equity: float,
                    earnings, now: dt.datetime) -> tuple[dict | None, str, dict]:
    """daily and earnings may be callables, so the extra lookups only happen on a real breakout."""
    """Decide on one watchlist name. Returns (ticket, reason, row for the website)."""
    last, avg, vol = _f(q, "last"), _f(q, "average_volume"), _f(q, "volume")
    bid, ask = _f(q, "bid"), _f(q, "ask")
    hi, lo, vwap, done = opening_range(bars_5m)
    row = {"ticker": name["ticker"], "source": name["source"], "last": last or None,
           "or_high": hi, "or_low": lo, "vwap": round(vwap, 2) if vwap else None}

    def no(why):
        row["note"] = why
        return None, why, row

    if (now.hour, now.minute) < OR_END or not done or hi is None:
        return no("Opening range still forming (9:30 to 10:00)")
    if (now.hour, now.minute) > LAST_ENTRY:
        return no("Past 11:30 AM, no new entries")
    if not last:
        return no("No quote")
    if last <= hi:
        return no(f"Waiting for a break above {hi:.2f}")
    if last > hi * (1 + BREAKOUT_MAX_EXT):
        return no(f"Already {100 * (last / hi - 1):.0f}% past the break, not chasing")
    if vwap and last < vwap:
        return no("Under VWAP")
    minutes = max(5, (now.hour * 60 + now.minute) - (9 * 60 + 30))
    pace = (vol / (avg * minutes / 390)) if avg else 0
    if pace < MIN_VOLUME_PACE:
        return no(f"Volume pace {pace:.1f}x, needs {MIN_VOLUME_PACE:g}x")
    if bid <= 0 or ask <= 0 or (ask - bid) / last > LIQ.momentum_max_stock_spread_pct:
        return no("Stock bid/ask too wide")
    daily = daily() if callable(daily) else daily
    earnings = earnings() if callable(earnings) else earnings
    closes = [float(b["close"]) for b in daily]
    if len(closes) < 21:
        return no("Not enough history")
    if len(closes) >= 6 and closes[-1] / closes[-6] > 2.0:
        return no("Already doubled this week")
    hold_until = (now.date() + dt.timedelta(days=HOLD_DAYS)).isoformat()
    if earnings is None:
        return no("Earnings date unknown")
    if earnings != "none" and earnings <= hold_until:
        return no(f"Earnings {earnings} inside the hold window")
    tech = TA.analyze(daily, None, pace)
    if tech["bull"] < MOMENTUM_MIN_TA:
        return no(f"Technicals {tech['bull']} bullish pts, needs {MOMENTUM_MIN_TA}")
    if tech["rsi"] is not None and tech["rsi"] > MOMENTUM_MAX_RSI:
        return no(f"RSI {tech['rsi']:.0f}, too extended")
    entry = round(min(last * 1.005, hi * (1 + BREAKOUT_MAX_EXT)), 2)
    stop = round(min(max(lo, entry * (1 - STOP_RANGE[1])), entry * (1 - STOP_RANGE[0])), 2)
    risk_per_share = entry - stop
    cfg = SLEEVES["momentum"]
    shares = math.floor(min(cfg["risk_pct"] * equity / risk_per_share, cfg["max_position_pct"] * equity / entry))
    if shares < 1:
        return no("Position size rounds to zero")
    target = round(entry + 2 * risk_per_share, 2)
    max_loss = round(risk_per_share * shares, 2)
    row["note"] = "Breakout, ticket built"
    return {
        "sleeve": "momentum", "kind": "stock", "structure": "stock", "ticker": name["ticker"],
        "sector": name["ticker"], "direction": "bullish", "expiration": hold_until, "hold_until": hold_until,
        "dte": HOLD_DAYS, "price": entry, "shares": shares, "qty": shares, "stop_price": stop,
        "target_price": target, "max_loss": max_loss, "max_profit": round((target - entry) * shares, 2),
        "stop_at": -max_loss, "target_at": round((target - entry) * shares, 2), "exit_dte": None,
        "pop": None, "earnings": earnings, "rel_volume": round(pace, 1), "liquidity_ok": True,
        "technicals": TA.summary(tech, "bullish"), "ta_score": tech["bull"],
        "liquidity": f"volume pace {pace:.1f}x normal, stock bid/ask {100 * (ask - bid) / last:.2f}%",
        "reason": (f"{name['source']}. Broke the {hi:.2f} opening-range high, above VWAP {vwap:.2f}, volume "
                   f"pace {pace:.1f}x. Stop {stop:.2f} under the range low ({100 * risk_per_share / entry:.0f}% "
                   f"risk), target {target:.2f} (2R), out by {hold_until}."),
    }, "ok", row


def breakouts(md, journal, quotes: dict, equity: float, earnings_for, now: dt.datetime | None) -> list[dict]:
    from zoneinfo import ZoneInfo
    now = now or dt.datetime.now(ZoneInfo("America/New_York"))
    day = now.date().isoformat()
    raw = journal.get(f"mom_watch:{day}")
    names = json.loads(raw) if raw else build_watchlist(journal, now.date())
    seen = {n["ticker"] for n in names}
    if (now.hour, now.minute) >= (9, 35):
        added = False
        for g in _gappers(quotes):
            if g["ticker"] not in seen:
                names.append({"ticker": g["ticker"], "source": g["source"]})
                seen.add(g["ticker"])
                added = True
        if added:
            journal.set(f"mom_watch:{day}", json.dumps(names))
    names = names[:MAX_LIVE_NAMES]
    if not ((9, 35) <= (now.hour, now.minute) <= LAST_ENTRY):
        # Outside entry hours: no bar lookups (keeps each run under a minute), just keep the table.
        prev = LAST_WATCH_ROWS
        old = {r["ticker"]: r for r in prev.get("rows", [])} if prev.get("date") == day else {}
        note = "Past 11:30 AM, no new entries" if (now.hour, now.minute) > LAST_ENTRY else "Waiting for the open"
        rows = [{**old.get(n["ticker"], {"ticker": n["ticker"], "source": n["source"]}), "note": note} for n in names]
        LAST_WATCH_ROWS.clear(); LAST_WATCH_ROWS.update({"date": day, "rows": rows})
        return []
    rows, tickets = [], []
    for n in names:
        q = quotes.get(n["ticker"]) or {}
        try:
            bars = md.timesales(n["ticker"], f"{day} 09:30", f"{day} {now:%H:%M}")
            tk = n["ticker"]
            t, why, row = breakout_ticket(n, q, bars, lambda: md.daily_history(tk, days=60), equity,
                                          lambda: earnings_for(tk), now)
        except Exception as e:
            t, row = None, {"ticker": n["ticker"], "source": n["source"], "note": f"Data error: {str(e)[:60]}"}
        rows.append(row)
        if t:
            tickets.append(t)
    LAST_WATCH_ROWS.clear(); LAST_WATCH_ROWS.update({"date": day, "rows": rows})
    return tickets


def fast_breakouts(md, journal, equity: float, earnings_for, now: dt.datetime) -> list[dict]:
    """1-minute check: only the names already on today's watchlist (gappers join on the 5-minute scan)."""
    raw = journal.get(f"mom_watch:{now.date().isoformat()}")
    names = json.loads(raw) if raw else []
    if not names:
        return []
    quotes = md.quotes([n["ticker"] for n in names[:MAX_LIVE_NAMES]])
    return breakouts(md, journal, quotes, equity, earnings_for, now)
