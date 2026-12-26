"""Position limits for the same-day ORB trades: per breakout, SPY+QQQ the same way, total, count."""
import datetime as dt
import os
import tempfile
import types
from zoneinfo import ZoneInfo

os.environ.setdefault("AGENT_DB", os.path.join(tempfile.mkdtemp(), "test.db"))

from agent import limits, risk  # noqa: E402
from agent.config import MAX_SAMEDAY_OPEN, SAME_DIR_RISK_PCT, SIGNAL_RISK_PCT, TOTAL_RISK_PCT  # noqa: E402

ET = ZoneInfo("America/New_York")


def pos(sleeve, ticker, direction, max_loss):
    return types.SimpleNamespace(sleeve=sleeve, ticker=ticker, direction=direction, max_loss=max_loss,
                                 sector="index", status="open", label=lambda: f"{ticker} {sleeve}")


def ticket(sleeve, ticker, direction, max_loss):
    return {"sleeve": sleeve, "ticker": ticker, "direction": direction, "max_loss": max_loss, "sector": "index",
            "earnings": "none", "liquidity_ok": True, "expiration": "2026-12-28"}


def test_settings_are_the_tested_ones():
    assert (SIGNAL_RISK_PCT, SAME_DIR_RISK_PCT, TOTAL_RISK_PCT, MAX_SAMEDAY_OPEN) == (0.20, 0.30, 0.40, 3)


def test_3x_etfs_count_toward_their_index_signal():
    assert limits.signal_of(pos("lev3x", "UPRO", "bullish", 5)) == ("SPY", True)
    assert limits.signal_of(pos("lev3x", "SPXU", "bullish", 5)) == ("SPY", False)   # SPXU trades a SPY break down
    assert limits.signal_of(pos("lev3x", "SQQQ", "bullish", 5)) == ("QQQ", False)
    assert limits.signal_of(pos("swing", "SPY", "bullish", 50)) is None


def test_room_on_a_730_account():
    held = [pos("zerodte", "SPY", "bullish", 120), pos("lev3x", "UPRO", "bullish", 10)]
    r = limits.room(held, 730, "SPY", True)
    assert r["signal"] == 146 - 130 and r["dollars"] == 16
    r = limits.room(held, 730, "QQQ", True)          # same direction: $219 - $130 = $89
    assert r["direction"] == 89 and r["dollars"] == 89
    r = limits.room(held, 730, "QQQ", False)         # QQQ breaking down: own $146, total $292 - $130
    assert r["dollars"] == 146
    held.append(pos("swing", "QQQ", "bullish", 150))  # swing counts toward the 40% total only
    assert limits.room(held, 730, "QQQ", False)["dollars"] == 292 - 280


def test_gate_blocks_over_the_breakout_budget():
    held = [pos("zerodte", "SPY", "bullish", 120)]
    ok = risk.gate(ticket("orblong", "SPY", "bullish", 26), held, 730)
    assert risk.gate_passed(ok)
    bad = risk.gate(ticket("orblong", "SPY", "bullish", 30), held, 730)
    failed = [c["check"] for c in bad if not c["passed"]]
    assert failed == ["9. Risk on this breakout"]


def test_gate_blocks_same_way_over_30_pct():
    held = [pos("zerodte", "SPY", "bullish", 140), pos("lev3x", "UPRO", "bullish", 6)]
    bad = risk.gate(ticket("zerodte", "QQQ", "bullish", 80), held, 730)
    assert [c["check"] for c in bad if not c["passed"]] == ["10. Risk on SPY+QQQ the same way"]
    ok = risk.gate(ticket("zerodte", "QQQ", "bullish", 70), held, 730)
    assert risk.gate_passed(ok)


def test_gate_blocks_a_fourth_same_day_trade():
    held = [pos("zerodte", "SPY", "bullish", 20), pos("lev3x", "UPRO", "bullish", 5),
            pos("zerodte", "QQQ", "bearish", 20)]
    bad = risk.gate(ticket("lev3x", "SQQQ", "bullish", 5), held, 2000)
    assert "8. Same-day trades open" in [c["check"] for c in bad if not c["passed"]]


def test_total_risk_limit_is_40_pct():
    held = [pos("swing", "SPY", "bullish", 150), pos("credit", "IWM", "bearish", 77)]
    bad = risk.gate(ticket("zerodte", "SPY", "bullish", 80), held, 730)
    assert "7. Total account risk" in [c["check"] for c in bad if not c["passed"]]


# ---------- the live ticket builder on a Thursday-like double breakout ----------
DAY = "2026-12-16"


def _bars5(base, n_after=1):
    out = []
    pts = [(base + 0.5, base - 1.0, base, 1e6)] * 6 + [(base + 1.2, base + 0.4, base + 1.0, 1.5e6)] * n_after
    for i, (h, l, c, v) in enumerate(pts):
        m = 9 * 60 + 30 + 5 * i
        out.append({"time": f"{DAY}T{m // 60:02d}:{m % 60:02d}:00", "open": c, "high": h, "low": l, "close": c,
                    "volume": v, "vwap": None})
    return out


class FakeMD:
    def __init__(self):
        self.px = {"SPY": 601.0, "QQQ": 501.0}

    def expirations(self, tk):
        return [DAY]

    def daily_history(self, tk, days=60):
        d0 = dt.date(2026, 11, 10)
        return [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "close": self.px[tk] - 30 + i} for i in range(30)]

    def timesales(self, tk, start, end, interval="5min"):
        if interval == "15min":
            return [{"time": f"2026-12-15T{9 + (i * 15 + 30) // 60:02d}:{(i * 15 + 30) % 60:02d}",
                     "close": self.px[tk] - 10 + i * 0.2} for i in range(26)]
        return _bars5(self.px[tk] - 1.0)

    def chain(self, tk, day):
        from tests.test_zerodte import chain
        return [o._replace(symbol=o.symbol.replace("SPY", tk)) if hasattr(o, "_replace") else o
                for o in chain(self.px[tk])]

    def quotes_bulk(self, syms):
        return {s: {"bid": 49.99, "ask": 50.0, "last": 50.0} for s in syms}


def test_ticket_builder_keeps_a_double_breakout_inside_the_limits(monkeypatch):
    from agent import main
    from agent.journal import Journal
    d = object.__new__(main.Desk)
    d.j = Journal(os.path.join(tempfile.mkdtemp(), "t.db"))
    d.md = FakeMD()
    monkeypatch.setattr(main.Desk, "price", lambda self, tk: self.md.px[tk])
    now = dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET)
    tix = d.zerodte_tickets(now)
    eq = d.j.book_equity()
    assert tix, d._zdte["notes"]
    assert len(tix) <= MAX_SAMEDAY_OPEN
    by_sig = {}
    for t in tix:
        tk, bull = limits.signal_of(t)
        by_sig[tk] = by_sig.get(tk, 0) + t["max_loss"]
    assert all(v <= SIGNAL_RISK_PCT * eq + 1e-6 for v in by_sig.values()), by_sig
    assert sum(by_sig.values()) <= SAME_DIR_RISK_PCT * eq + 1e-6     # both broke up
    # Placing them in order passes the gate each time.
    placed = []
    for t in tix:
        g = risk.gate(t, placed, eq)
        assert risk.gate_passed(g), [c for c in g if not c["passed"]]
        placed.append(types.SimpleNamespace(**{k: t.get(k) for k in ("sleeve", "ticker", "direction", "max_loss")},
                                            sector="index", label=lambda: "x"))


def _desk(monkeypatch):
    from agent import main
    from agent.journal import Journal
    d = object.__new__(main.Desk)
    d.j = Journal(os.path.join(tempfile.mkdtemp(), "t.db"))
    d.md = FakeMD()
    monkeypatch.setattr(main.Desk, "price", lambda self, tk: self.md.px[tk])
    return d


def test_one_entry_per_breakout(monkeypatch):
    d = _desk(monkeypatch)
    d.j.set(f"zerodte_taken:{DAY}:SPY", "x")
    tix = d.zerodte_tickets(dt.datetime(2026, 12, 16, 10, 15, tzinfo=ET))
    assert not [t for t in tix if limits.signal_of(t)[0] == "SPY"]
    assert d._zdte["notes"]["SPY"] == "Already traded today"


def test_day_stop_at_minus_10_pct(monkeypatch):
    d = _desk(monkeypatch)
    d.open_pnl_now = 0.0
    assert d._day_stopped("2026-12-28") is False          # first call records the start: $500
    d.open_pnl_now = -45.0
    assert d._day_stopped("2026-12-28") is False
    d.open_pnl_now = -50.0
    assert d._day_stopped("2026-12-28") is True
    assert d._day_stopped("2026-12-29") is False          # a new day starts fresh
