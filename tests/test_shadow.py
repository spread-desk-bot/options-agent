"""Shadow test of 5-minute vs 1-minute ORB entries: records both, marks them, never places orders."""
import datetime as dt

import pytest
import os
import tempfile
from zoneinfo import ZoneInfo

os.environ.setdefault("AGENT_DB", os.path.join(tempfile.mkdtemp(), "test.db"))

from agent import shadow, strats  # noqa: E402
from tests.test_zerodte import DAY, chain  # noqa: E402

ET = ZoneInfo("America/New_York")


def bars(step, n_range, breakout_at=None):
    """Opening range 599-600.5, then a close at 601 from `breakout_at` (minutes after 10:00)."""
    out, m = [], 9 * 60 + 30
    while m < 9 * 60 + 30 + n_range:
        hh, mm = divmod(m, 60)
        after = m + step - 1 >= 600 + (breakout_at if breakout_at is not None else 999)
        c = 601.0 if after else 600.0
        out.append({"time": f"{DAY}T{hh:02d}:{mm:02d}:00", "open": c, "high": max(c, 600.5) if m < 600 else c + 0.1,
                    "low": 599.0 if m < 600 else c - 0.1, "close": c, "volume": 1e6, "vwap": None})
        m += step
    return out


class MD:
    def __init__(self, at_minute):
        self.at = at_minute          # minutes after 10:00 when the 1-minute close breaks out
        self.q = {}

    def expirations(self, tk):
        return [DAY]

    def daily_history(self, tk, days=60):
        d0 = dt.date(2026, 11, 10)
        rows = [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "close": 570 + i, "high": 571 + i,
                 "low": 569 + i} for i in range(30)]
        rows[-1].update(close=602.0, high=603.0, low=598.0)     # Dec 9 in this data: prior day
        return rows

    def timesales(self, tk, start, end, interval="5min", session="open"):
        if session == "all":       # overnight: Asia high 601.5, London 600.8, pre-market 600.6
            return [{"time": f"{DAY}T01:00:00", "open": 600, "high": 601.5, "low": 599.5, "close": 600, "volume": 1},
                    {"time": f"{DAY}T05:00:00", "open": 600, "high": 600.8, "low": 599.6, "close": 600, "volume": 1},
                    {"time": f"{DAY}T09:00:00", "open": 600, "high": 600.6, "low": 599.7, "close": 600, "volume": 1}]
        if interval == "15min":
            return [{"time": f"2026-12-15T{9 + (i * 15 + 30) // 60:02d}:{(i * 15 + 30) % 60:02d}",
                     "close": 590 + i * 0.2} for i in range(26)]
        stop = int(end[11:13]) * 60 + int(end[14:16]) - 9 * 60 - 30
        if interval == "1min":
            return bars(1, stop, self.at)
        return bars(5, stop, self.at)

    def chain(self, tk, day):
        return chain(601.0)

    def quotes_bulk(self, syms):
        return {s: self.q.get(s, {"bid": 0.0, "ask": 0.0}) for s in syms}


class Desk:
    def __init__(self, md):
        from agent.journal import Journal
        self.j = Journal(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.md = md

    def price(self, tk):
        return 601.0


def at(h, m):
    return dt.datetime(2026, 12, 16, h, m, tzinfo=ET)


@pytest.fixture(autouse=True)
def _start(monkeypatch):
    monkeypatch.setattr(shadow, "START", DAY)
    monkeypatch.setattr(shadow, "VARIANT_START", {})


def test_one_minute_close_enters_before_the_five_minute_close():
    d = Desk(MD(at_minute=2))       # the 10:02 one-minute bar closes past the range
    shadow.tick(d, at(10, 3))
    got = {r[0]: r[1] for r in d.j.db.execute("select variant, entry_at from shadow where ticker='SPY'")}
    assert "1m" in got and "5m" not in got       # the 10:00-10:05 five-minute bar hasn't closed yet
    shadow.tick(d, at(10, 6))
    got = {r[0]: r[1] for r in d.j.db.execute("select variant, entry_at from shadow where ticker='SPY'")}
    assert {"1m", "5m"} <= set(got) and got["1m"] < got["5m"]
    shadow.tick(d, at(10, 7))                    # one entry per version per day
    n = d.j.db.execute("select count(*) from shadow where ticker='SPY'").fetchone()[0]
    assert n == 3                                # 5-minute, 1-minute, 5-minute with the 5-day trend


def test_exits_follow_the_live_spread_rules():
    md = MD(at_minute=2)
    d = Desk(md)
    shadow.tick(d, at(10, 6))
    row = d.j.db.execute("select id, long_occ, short_occ, entry, stop from shadow where ticker='SPY' and "
                         "variant='5m'").fetchone()
    _, lo, sh, entry, stop = row
    assert stop == -0.30                          # SPY stop
    def setv(v):                                  # spread mid = v + 0.02 so the marked value is v
        md.q = {lo: {"bid": v + 0.03, "ask": v + 0.03}, sh: {"bid": 0.01, "ask": 0.01}}
    setv(entry * 2.05)                           # +105%: a third sold, stop to breakeven
    shadow.tick(d, at(11, 0))
    st, stage, stp = d.j.db.execute("select status, stage, stop from shadow where id=?", (row[0],)).fetchone()
    assert (st, stage, stp) == ("open", 1, 0.0)
    setv(entry)                                   # back to breakeven: closed, keeps the banked third
    shadow.tick(d, at(11, 1))
    st, r, why = d.j.db.execute("select status, r, why from shadow where id=?", (row[0],)).fetchone()
    assert st == "closed" and why == "breakeven stop" and abs(r - 1.05 / 3) < 0.01


def test_everything_closes_at_330_and_reports_once():
    md = MD(at_minute=2)
    d = Desk(md)
    shadow.tick(d, at(10, 6))
    for lo, sh in d.j.db.execute("select long_occ, short_occ from shadow").fetchall():
        md.q[lo] = {"bid": 0.50, "ask": 0.52}
        md.q[sh] = {"bid": 0.10, "ask": 0.12}
    out = shadow.tick(d, at(15, 31))
    assert d.j.db.execute("select count(*) from shadow where status='open'").fetchone()[0] == 0
    assert out and out[0].startswith("Shadow test (no orders)")
    assert shadow.tick(d, at(15, 32)) == []
    s = shadow.summary(d.j)
    assert s["totals"]["5m"]["trades"] >= 1 and s["totals"]["1m"]["trades"] >= 1


def test_never_places_orders():
    import inspect
    src = inspect.getsource(shadow)
    assert "paper" not in src.lower().replace("no orders", "") and ".place" not in src and "submit" not in src
    assert strats.build_zerodte.__defaults__[-1] == 5     # live entries still use 5-minute closes


def test_starts_on_dec_29(monkeypatch):
    monkeypatch.setattr(shadow, "START", "2026-12-29")
    d = Desk(MD(at_minute=2))
    assert shadow.tick(d, at(10, 6)) == []
    assert d.j.db.execute("select count(*) from sqlite_master where name='shadow'").fetchone()[0] == 0


def test_gap_and_level_tags_and_rule_totals():
    md = MD(at_minute=2)
    d = Desk(md)
    shadow.tick(d, at(10, 6))
    gap, room = d.j.db.execute("select gap, room from shadow where ticker='SPY' and variant='5m'").fetchone()
    assert gap == round((600.0 / 602.0 - 1) * 100, 3)        # opened below the prior close, trade is long
    assert room == round((601.5 - 601.0) / 1.5, 3)            # Asia high half a dollar above, range $1.50
    for lo, sh in d.j.db.execute("select long_occ, short_occ from shadow").fetchall():
        md.q[lo] = {"bid": 0.50, "ask": 0.52}
        md.q[sh] = {"bid": 0.10, "ask": 0.12}
    shadow.tick(d, at(15, 31))
    s = shadow.summary(d.j)
    by = {r["rule"]: r for r in s["rules"]}
    assert by["all"]["5m"]["trades"] >= 1 and by["both"]["5m"]["trades"] == 0
    assert set(s["trades"][0]["skipped_by"]) == {"gap", "level", "both"}


def test_five_day_trend_version_takes_what_the_20_day_check_skips():
    md = MD(at_minute=2)
    d0 = dt.date(2026, 11, 10)
    closes = [620.0] * 25 + [590.0, 592.0, 594.0, 596.0, 598.0]   # under the 20-day average, over the 5-day
    md.daily_history = lambda tk, days=60: [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "close": c,
                                             "high": c + 1, "low": c - 1} for i, c in enumerate(closes)]
    d = Desk(md)
    shadow.tick(d, at(10, 6))
    got = {r[0] for r in d.j.db.execute("select variant from shadow where ticker='SPY'")}
    assert got == {"5d"}


def test_five_day_version_starts_jan_2(monkeypatch):
    monkeypatch.setattr(shadow, "VARIANT_START", {"5d": "2027-01-02"})
    d = Desk(MD(at_minute=2))
    shadow.tick(d, at(10, 6))
    assert {r[0] for r in d.j.db.execute("select variant from shadow")} == {"5m", "1m"}
