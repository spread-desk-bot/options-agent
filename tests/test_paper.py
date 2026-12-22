"""Paper trading engine against a fake Tradier sandbox (no network)."""
import os
import tempfile
import datetime as dt

import pytest

from agent import paper as P
from agent import risk
from agent.journal import Journal
from agent.tradier import OptionQuote


class FakeBroker:
    def __init__(self):
        self.orders = {}
        self.next_id = 100
        self.placed = []

    def account_id(self):
        return "VA000TEST"

    def place_spread(self, account, underlying, legs, qty, price, kind, tag=None, preview=False):
        self.next_id += 1
        self.orders[str(self.next_id)] = {"id": self.next_id, "status": "open", "avg_fill_price": None}
        self.placed.append({"underlying": underlying, "legs": legs, "qty": qty, "price": price, "kind": kind})
        return {"id": self.next_id, "status": "ok"}

    def fill(self, oid, price):
        self.orders[str(oid)].update(status="filled", avg_fill_price=price)

    def get_order(self, account, oid):
        return self.orders[str(oid)]


EXP = (dt.date.today() + dt.timedelta(days=36)).isoformat()


def ticket():
    return {"ticker": "QQQ", "sector": "index", "direction": "bullish", "structure": "bull_put",
            "expiration": EXP, "legs": {"short_put": 545.0, "long_put": 544.0}, "width": 1.0,
            "occ": {"short_put": "QQQ270115P00545000", "long_put": "QQQ270115P00544000"},
            "credit_mid": 0.318, "qty": 1}


@pytest.fixture
def j():
    return Journal(os.path.join(tempfile.mkdtemp(), "p.db"))


def test_refuses_production():
    with pytest.raises(RuntimeError):
        P.Paper(FakeBroker(), None, "production")


def test_rounding():
    assert P.round_credit(0.318, 0.01) == 0.31
    assert P.round_credit(0.318, 0.05) == 0.30
    assert P.round_debit(0.161, 0.01) == 0.17
    assert P.round_debit(0.161, 0.05) == 0.20
    assert P.round_debit(0.0, 0.05) == 0.05


class FakeLive:
    """Live quotes: a chain per (ticker, expiration) and stock quotes, set by each test."""
    def __init__(self):
        self.chains, self.stocks = {}, {}

    def chain(self, ticker, expiration):
        return self.chains.get(ticker, [])

    def quotes(self, syms):
        return {s: self.stocks[s] for s in syms if s in self.stocks}


def put_chain(exp, short_bid, short_ask, long_bid, long_ask):
    return [OptionQuote("QQQ270115P00545000", "put", 545, exp, short_bid, short_ask, 100, 10, -.2, -.01, .1, 0, .3),
            OptionQuote("QQQ270115P00544000", "put", 544, exp, long_bid, long_ask, 100, 10, -.15, -.01, .1, 0, .3)]


def test_full_paper_round_trip_on_live_prices(j):
    b, live = FakeBroker(), FakeLive()
    pp = P.Paper(b, j, "sandbox", live=live)
    assert "PAPER ORDER" in pp.enter(ticket())
    order = b.placed[0]
    assert order["kind"] == "credit" and order["price"] == 0.31
    p = j.open_positions()[0]
    assert p.status == "pending" and p.fill_model == "live"
    # Market too thin: natural credit 0.25, mid 0.29, below our 0.31 limit -> no fill
    live.chains["QQQ"] = put_chain(p.expiration, 0.40, 0.44, 0.15, 0.19)
    assert pp.sync() == [] and j.open_positions()[0].status == "pending"
    # The sandbox "fills" on stale prices: ignored
    b.fill(101, -0.45)
    assert pp.sync() == []
    # Live natural credit reaches the limit (0.48 bid - 0.15 ask = 0.33): fills at the market, 0.33
    live.chains["QQQ"] = put_chain(p.expiration, 0.48, 0.50, 0.13, 0.15)
    notes = pp.sync()
    p = j.open_positions()[0]
    assert p.status == "open" and p.credit == 0.33 and "live prices" in notes[0]
    # Exit: buying it back costs the short's ask minus the long's bid
    live.chains["QQQ"] = put_chain(p.expiration, 0.14, 0.16, 0.01, 0.02)
    c = risk.check_position(p, 600, live.chains["QQQ"], "none")
    msg = pp.exit(c, "target")
    assert "PAPER CLOSED" in msg and "$0.15" in msg
    assert j.open_positions() == [] and j.closed_positions()[0].realized == 18.0
    assert j.stats()["win_rate"] == 100.0 and j.stats()["excluded"] == 0


def test_mid_limit_fills_only_after_working_two_minutes():
    px = {"open_pay": -0.27, "close_get": -0.35, "mid": -0.31}
    assert P.entry_fill("credit", 0.31, px, 30) is None
    assert P.entry_fill("credit", 0.31, px, 150) == 0.31
    stock = {"bid": 2.98, "ask": 3.02, "mid": 3.00}
    assert P.entry_fill("stock", 3.00, stock, 30) is None
    assert P.entry_fill("stock", 3.03, stock, 0) == 3.02
    debit = {"open_pay": 0.48, "close_get": 0.40, "mid": 0.44}
    assert P.entry_fill("debit", 0.43, debit, 600) is None   # the SPY case: mid above the limit
    assert P.entry_fill("debit", 0.48, debit, 0) == 0.48


def test_unfilled_entry_expires_next_day(j):
    b, live = FakeBroker(), FakeLive()
    pp = P.Paper(b, j, "sandbox", live=live)
    pp.enter(ticket())
    pid = j.open_positions()[0].id
    j.update_position(pid, opened_at=(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat())
    notes = pp.sync()
    assert "expired" in notes[0] and j.open_positions() == []


def test_sandbox_fills_dont_count_in_the_scorecard(j):
    pid = j.add_position(ticker="IWM", structure="bear_call", direction="bearish", sector="index",
                         expiration="2027-01-22", credit=0.18, qty=1, max_loss=82, mode="paper")
    j.close_generic(pid, 9.0, 0.09, "target")
    st = j.stats()
    assert st["trades"] == 0 and st["excluded"] == 1


def test_reanchor_keeps_stop_distance_after_a_lower_fill():
    from agent.paper import reanchor
    # planned 1.50 with a 4% stop at 1.44; sandbox filled at 1.45
    stop, target = reanchor(1.50, 1.45, 1.44, 1.62)
    assert stop == round(1.45 * 0.96, 2) and stop < 1.40
    assert target == round(1.45 * 1.08, 2)
    # never tighter than 4%
    stop, _ = reanchor(3.00, 3.00, 2.99, None)
    assert stop == 2.88


class StockBroker(FakeBroker):
    def __init__(self):
        super().__init__()
        self.stops, self.cancelled, self.sells = [], [], []

    def _new(self, **kw):
        self.next_id += 1
        self.orders[str(self.next_id)] = {"id": self.next_id, "status": "open", "avg_fill_price": None, **kw}
        return {"id": self.next_id, "status": "ok"}

    def place_equity(self, account, symbol, side, qty, price, tag=None):
        if side == "sell":
            self.sells.append(qty)
        return self._new(side=side)

    def place_stop(self, account, symbol, qty, stop, tag=None):
        self.stops.append(stop)
        return self._new(side="sell", stop=stop)

    def cancel_order(self, account, oid):
        self.cancelled.append(str(oid))
        self.orders[str(oid)]["status"] = "canceled"
        return {}


def stock_ticket():
    return {"ticker": "ABCD", "sector": "ABCD", "direction": "bullish", "structure": "stock", "sleeve": "momentum",
            "kind": "stock", "price": 3.00, "shares": 10, "qty": 10, "stop_price": 2.85, "target_price": 3.30,
            "expiration": EXP, "hold_until": EXP, "max_loss": 1.5}


def test_stock_fills_at_the_live_ask_and_exits_at_the_live_bid(j):
    import types
    b, live = StockBroker(), FakeLive()
    pp = P.Paper(b, j, "sandbox", live=live)
    pp.enter(stock_ticket())
    live.stocks["ABCD"] = {"bid": 2.98, "ask": 2.99}
    notes = pp.sync()
    pos = j.open_positions()[0]
    assert pos.status == "open" and pos.credit == 2.99 and b.stops == []  # no sandbox resting stop
    live.stocks["ABCD"] = {"bid": 3.31, "ask": 3.33}
    msg = pp.exit(types.SimpleNamespace(position=pos, debit=None), "target")
    assert "sold at the bid $3.31" in msg and round(j.closed_positions()[0].realized, 2) == 3.2


def test_extended_hours_exit_needs_the_bid_at_the_limit(j):
    import types
    b, live = StockBroker(), FakeLive()
    pp = P.Paper(b, j, "sandbox", live=live)
    pp.enter(stock_ticket())
    live.stocks["ABCD"] = {"bid": 2.99, "ask": 3.00}
    pp.sync()
    pos = j.open_positions()[0]
    live.stocks["ABCD"] = {"bid": 3.29, "ask": 3.35}
    assert "wouldn't fill" in pp.exit(types.SimpleNamespace(position=pos, debit=None), "target",
                                      session="post", limit=3.31)
    live.stocks["ABCD"] = {"bid": 3.32, "ask": 3.35}
    msg = pp.exit(types.SimpleNamespace(position=pos, debit=None), "target", session="post", limit=3.32)
    assert "after hours" in msg and j.open_positions() == []


def test_extended_session_windows():
    import datetime as dt
    from agent.main import extended_session
    d = lambda h, m: dt.datetime(2026, 12, 16, h, m)
    assert extended_session(d(6, 59)) is None
    assert extended_session(d(7, 0)) == "pre" and extended_session(d(9, 20)) == "pre"
    assert extended_session(d(9, 30)) is None and extended_session(d(12, 0)) is None
    assert extended_session(d(16, 0)) == "post" and extended_session(d(19, 50)) == "post"
    assert extended_session(d(19, 55)) is None


def test_orb_entry_limit_chases_toward_the_ask():
    from agent import paper as P
    # mid 0.45, ask-side 0.48: pay 0.48 (inside the $0.05 chase), fills at once at the natural
    assert min(0.48, 0.45 + P.ORB_CHASE) == 0.48
    assert P.entry_fill("debit", 0.48, {"open_pay": 0.48, "mid": 0.45}, 5) == 0.48
    # ask 0.60 is too far: limit stays 0.50, waits like any limit
    assert min(0.60, 0.45 + P.ORB_CHASE) == 0.50
    assert P.entry_fill("debit", 0.50, {"open_pay": 0.60, "mid": 0.55}, 600) is None
