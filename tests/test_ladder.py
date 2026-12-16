import os
import tempfile

import pytest

from agent import ladder
from agent.journal import Journal

LEGS = '[{"side": "long", "type": "call", "strike": 694, "occ": "A"}, {"side": "short", "type": "call", "strike": 695, "occ": "B"}]'


@pytest.fixture
def j():
    return Journal(os.path.join(tempfile.mkdtemp(), "l.db"))


def stock(j, shares=50, entry=3.00, stop=2.70):
    pid = j.add_position(ticker="ABCD", structure="stock", direction="bullish", sector="ABCD", expiration="2027-01-01",
                         credit=entry, qty=shares, max_loss=(entry - stop) * shares, mode="paper", sleeve="momentum",
                         kind="stock", shares=shares, stop_price=stop, target_price=entry + 0.6, entry_net=-entry)
    p = j.position(pid)
    j.update_position(pid, **ladder.init(p))
    return j.position(pid)


def test_stock_ladder_sells_40_20_20_and_trails(j):
    p = stock(j)
    assert p.r_unit == 0.30 and p.target_price == 4.50          # cap at +5R
    upd, sells, notes = ladder.step(p, 3.31, None)               # +1R
    assert [(s.qty, s.stage) for s in sells] == [(20, 1)] and upd["stop_price"] == 3.00
    j.partial_close(p.id, 20, 6.2, {k: v for k, v in upd.items()})
    p = j.position(p.id)
    assert p.shares == 30 and p.realized_partial == 6.2
    upd, sells, _ = ladder.step(p, 3.95, None)                   # jumps past +2R and +3R at once
    assert [(s.qty, s.stage) for s in sells] == [(10, 2), (10, 3)]
    assert upd["tp_stage"] == 3 and upd["stop_price"] == round(3.95 - 0.30, 2)   # runner trails 1R under the high
    j.partial_close(p.id, 20, 17.0, upd)
    p = j.position(p.id)
    assert p.shares == 10
    total = j.close_generic(p.id, 5.0, 3.50, "stop")
    assert total == round(6.2 + 17.0 + 5.0, 2)


def test_one_contract_spread_gets_the_stop_ladder_without_sells(j):
    pid = j.add_position(ticker="SPY", structure="bull_call", direction="bullish", sector="index",
                         expiration="2026-12-16", credit=0.40, qty=1, max_loss=40, max_profit=60, stop_at=-20,
                         target_at=20, mode="paper", sleeve="zerodte", kind="debit", entry_net=-0.40,
                         legs_json=LEGS)
    p = j.position(pid)
    j.update_position(pid, **ladder.init(p))
    p = j.position(pid)
    assert p.target_at == 57.0                                   # cap at 95% of max profit
    assert ladder.stage_levels(p) == [20.0, 36.0, 51.0]           # min(kR, 35/60/85% of max profit)
    upd, sells, notes = ladder.step(p, None, 22.0)
    assert sells == [] and upd["stop_at"] == 0.0 and "too small to split" in notes[0]
    j.update_position(pid, **upd)
    upd, sells, _ = ladder.step(j.position(pid), None, 40.0)
    assert upd["stop_at"] == 20.0                                 # stop up to the stage-1 level


def test_credit_spread_moves_to_breakeven_at_a_quarter_of_the_credit(j):
    pid = j.add_position(ticker="IWM", structure="bear_call", direction="bearish", sector="index",
                         expiration="2027-01-22", credit=0.40, qty=1, max_loss=60, stop_at=-40, target_at=20,
                         mode="paper", kind="credit", entry_net=0.40, short_call=274, long_call=275)
    p = j.position(pid)
    j.update_position(pid, **ladder.init(p))
    p = j.position(pid)
    assert ladder.stage_levels(p) == [10.0]
    upd, sells, _ = ladder.step(p, None, 11.0)
    assert sells == [] and upd["stop_at"] == 0.0


def test_desk_ladder_banks_partials_in_paper(j):
    import types
    import agent.main as m
    from agent import risk
    p = stock(j)

    class PaperStub:
        def partial_exit(self, pos, qty, stage, fields):
            j.partial_close(pos.id, qty, (3.31 - 3.00) * qty, fields)
            return f"TP{stage}: sold {qty}"

    desk = object.__new__(m.Desk)
    desk.j, desk.paper = j, PaperStub()
    c = risk.check_position(p, 3.31, [], "none")
    p2, c2, notes = desk._ladder(p, c, [], 3.31, "none", True)
    assert p2.shares == 30 and p2.stop_price == 3.00 and p2.tp_stage == 1
    assert any("TP1" in n for n in notes) and round(p2.realized_partial, 2) == 6.2
    assert j.book_equity() == round(500 + 6.2, 2)
