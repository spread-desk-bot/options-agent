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


def test_stock_ladder_sells_40_20_20_at_10_20_30_pct_and_trails(j):
    p = stock(j)
    assert p.r_unit == 0.30 and p.target_price == 4.50          # cap at +50%
    assert ladder.stage_levels(p) == [3.30, 3.60, 3.90]          # +10/+20/+30%
    upd, sells, notes = ladder.step(p, 3.31, None)
    assert [(s.qty, s.stage) for s in sells] == [(20, 1)] and upd["stop_price"] == 3.00
    j.partial_close(p.id, 20, 6.2, {k: v for k, v in upd.items()})
    p = j.position(p.id)
    assert p.shares == 30 and p.realized_partial == 6.2
    upd, sells, _ = ladder.step(p, 4.20, None)                   # jumps past +20% and +30% at once
    assert [(s.qty, s.stage) for s in sells] == [(10, 2), (10, 3)]
    assert upd["tp_stage"] == 3 and upd["stop_price"] == 3.78    # runner trails 10% under the high
    j.partial_close(p.id, 20, 17.0, upd)
    p = j.position(p.id)
    assert p.shares == 10
    total = j.close_generic(p.id, 5.0, 3.50, "stop")
    assert total == round(6.2 + 17.0 + 5.0, 2)


def test_old_r_based_ladder_is_moved_to_pct_stages(j):
    p = stock(j, shares=20, entry=5.90, stop=5.44)
    j.update_position(p.id, r_unit=0.46, target_price=8.20)      # what the R ladder left behind
    p = j.position(p.id)
    upd = ladder.init(p)
    assert upd == {"r_unit": 0.59, "target_price": 8.85}
    j.update_position(p.id, **upd)
    assert ladder.init(j.position(p.id)) == {}
    assert ladder.stage_levels(j.position(p.id)) == [6.49, 7.08, 7.67]


def test_one_contract_spread_gets_the_stop_ladder_without_sells(j):
    pid = j.add_position(ticker="SPY", structure="bull_call", direction="bullish", sector="index",
                         expiration="2026-12-16", credit=0.40, qty=1, max_loss=40, max_profit=60, stop_at=-20,
                         target_at=20, mode="paper", sleeve="zerodte", kind="debit", entry_net=-0.40,
                         legs_json=LEGS)
    p = j.position(pid)
    j.update_position(pid, **ladder.init(p))
    p = j.position(pid)
    assert p.target_at == 57.0                                   # cap at 95% of max profit
    assert ladder.stage_levels(p) == [10.0, 20.0, 30.0]           # +25/+50/+75% of the $40 debit
    upd, sells, notes = ladder.step(p, None, 11.0)
    assert sells == [] and upd["stop_at"] == 0.0 and "too small to split" in notes[0]
    j.update_position(pid, **upd)
    upd, sells, _ = ladder.step(j.position(pid), None, 21.0)
    assert upd["stop_at"] == 10.0                                 # stop up to the stage-1 level


def test_wide_spread_stages_are_capped_by_max_profit(j):
    pid = j.add_position(ticker="QQQ", structure="bull_call", direction="bullish", sector="index",
                         expiration="2027-01-15", credit=2.00, qty=1, max_loss=200, max_profit=100, stop_at=-100,
                         target_at=50, mode="paper", sleeve="debit", kind="debit", entry_net=-2.00,
                         legs_json=LEGS)
    p = j.position(pid)
    assert ladder.stage_levels(p) == [35.0, 60.0, 85.0]           # min(+25/50/75% of $200, 35/60/85% of $100)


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


def test_ladder_stop_is_not_reset_by_the_too_close_check(j):
    from agent.paper import Paper
    p = stock(j, shares=20, entry=5.90, stop=5.44)
    j.update_position(p.id, status="open", mode="paper", tp_stage=1, stop_price=5.66, target_price=6.82)
    paper = object.__new__(Paper)
    paper.j = j
    paper._check_stock_stops("acct")
    q = j.position(p.id)
    assert q.stop_price == 5.90 and q.target_price == 8.85      # back to breakeven and the +50% cap
    paper._check_stock_stops("acct")
    assert j.position(p.id).stop_price == 5.90


def test_orb_sells_a_third_at_double_and_moves_stop_to_breakeven(j):
    pid = j.add_position(ticker="SPY", structure="bull_call", direction="bullish", sector="index",
                         expiration="2026-12-17", credit=0.40, qty=3, max_loss=120, max_profit=180, stop_at=-60,
                         target_at=171, mode="paper", sleeve="zerodte", kind="debit", entry_net=-0.40,
                         legs_json=LEGS)
    p = j.position(pid)
    assert ladder.orb_step(p, 100.0) == ({}, [], [])             # +83%, not yet
    upd, sells, notes = ladder.orb_step(p, 125.0)
    assert [(s.qty, s.stage) for s in sells] == [(1, 1)]
    assert upd["stop_at"] == 0.0 and upd["tp_stage"] == 1 and upd["qty"] == 2
    j.partial_close(pid, 1, 41.7, {k: v for k, v in upd.items() if k != "qty"})
    p = j.position(pid)
    assert p.qty == 2 and p.stop_at == 0.0 and ladder.orb_step(p, 90.0) == ({}, [], [])
    one = j.add_position(ticker="QQQ", structure="bear_put", direction="bearish", sector="index",
                         expiration="2026-12-17", credit=0.45, qty=1, max_loss=45, max_profit=55, stop_at=-22.5,
                         target_at=52, mode="paper", sleeve="zerodte", kind="debit", entry_net=-0.45, legs_json=LEGS)
    upd, sells, _ = ladder.orb_step(j.position(one), 46.0)
    assert sells == [] and upd["stop_at"] == 0.0 and "qty" not in upd
