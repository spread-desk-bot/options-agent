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


def test_full_paper_round_trip(j):
    b = FakeBroker()
    pp = P.Paper(b, j, "sandbox")
    msg = pp.enter(ticket())
    assert "PAPER ORDER" in msg
    order = b.placed[0]
    assert order["kind"] == "credit" and order["price"] == 0.31
    sides = [leg[:2] for leg in order["legs"]]
    assert ("QQQ270115P00545000", "sell_to_open") in sides
    assert ("QQQ270115P00544000", "buy_to_open") in sides
    p = j.open_positions()[0]
    assert p.status == "pending" and p.mode == "paper"
    assert len(j.open_positions()) == 1  # a working order uses a slot

    b.fill(101, -0.32)  # Tradier can report credits as negative
    notes = pp.sync()
    p = j.open_positions()[0]
    assert p.status == "open" and p.credit == 0.32 and p.max_loss == 68.0 and "FILL" in notes[0]

    exp = p.expiration
    chain = [OptionQuote("s", "put", 545, exp, 0.15, 0.17, 100, 1, -.1, -.01, .1, 0, .3),
             OptionQuote("l", "put", 544, exp, 0.0, 0.02, 100, 1, -.08, -.01, .1, 0, .3)]
    c = risk.check_position(p, 600, chain, "none")
    assert any(k == "target" for k, _ in c.alerts)
    assert "PAPER CLOSE" in pp.exit(c, "target")
    close = b.placed[1]
    assert close["kind"] == "debit" and ("QQQ270115P00545000", "buy_to_close") in [x[:2] for x in close["legs"]]
    assert j.open_positions()[0].status == "closing"

    b.fill(102, 0.16)
    notes = pp.sync()
    assert "Realized $+16.00" in notes[0]
    assert j.open_positions() == []
    assert j.book_equity() == 516.0
    assert j.stats()["win_rate"] == 100.0


def test_cancelled_entry_frees_slot(j):
    b = FakeBroker()
    pp = P.Paper(b, j, "sandbox")
    pp.enter(ticket())
    b.orders["101"]["status"] = "expired"
    notes = pp.sync()
    assert "expired" in notes[0]
    assert j.open_positions() == []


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


def test_stock_fill_places_resting_stop_and_exit_cancels_it(j):
    b = StockBroker()
    pp = P.Paper(b, j, "sandbox")
    pp.enter(stock_ticket())
    pos = j.open_positions()[0]
    b.fill(pos.open_order_id, 3.00)
    notes = pp.sync()
    assert b.stops == [2.85] and any("Resting stop" in n for n in notes)
    pos = j.open_positions()[0]
    assert pos.stop_order_id
    check = risk.check_position(pos, 3.31, [], "none")
    pp.exit(check, "target")
    assert pos.stop_order_id in b.cancelled and b.sells == [10]


def test_resting_stop_fill_closes_the_position(j):
    b = StockBroker()
    pp = P.Paper(b, j, "sandbox")
    pp.enter(stock_ticket())
    pos = j.open_positions()[0]
    b.fill(pos.open_order_id, 3.00)
    pp.sync()
    pos = j.open_positions()[0]
    b.fill(pos.stop_order_id, 2.84)
    notes = pp.sync()
    assert not j.open_positions() and any("STOPPED OUT" in n for n in notes)
    assert round(j.closed_positions()[0].realized, 2) == -1.6


def test_extended_hours_exit_uses_a_limit_in_the_session_and_reopens_if_it_expires(j):
    import types

    class ExtBroker(StockBroker):
        def place_equity(self, account, symbol, side, qty, price, tag=None, duration="day"):
            if side == "sell":
                self.sells.append((qty, price, duration))
            return self._new(side=side)

    b = ExtBroker()
    pp = P.Paper(b, j, "sandbox")
    pp.enter(stock_ticket())
    pos = j.open_positions()[0]
    b.fill(pos.open_order_id, 3.00)
    pp.sync()
    pos = j.open_positions()[0]
    msg = pp.exit(types.SimpleNamespace(position=pos, debit=None), "target", session="post", limit=3.31)
    assert b.sells == [(10, 3.31, "post")] and "after-hours" in msg
    assert pos.stop_order_id in b.cancelled
    closing = j.positions_with_status("closing")[0]
    b.orders[str(closing.close_order_id)]["status"] = "expired"
    pp.sync()
    reopened = j.open_positions()[0]
    assert reopened.status == "open" and reopened.stop_order_id  # resting stop put back


def test_extended_session_windows():
    import datetime as dt
    from agent.main import extended_session
    d = lambda h, m: dt.datetime(2026, 12, 16, h, m)
    assert extended_session(d(6, 59)) is None
    assert extended_session(d(7, 0)) == "pre" and extended_session(d(9, 20)) == "pre"
    assert extended_session(d(9, 30)) is None and extended_session(d(12, 0)) is None
    assert extended_session(d(16, 0)) == "post" and extended_session(d(19, 50)) == "post"
    assert extended_session(d(19, 55)) is None
