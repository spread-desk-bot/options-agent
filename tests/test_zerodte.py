import datetime as dt
from zoneinfo import ZoneInfo

from agent import strats
from agent.levels import levels
from agent.tradier import OptionQuote

ET = ZoneInfo("America/New_York")
DAY = "2026-12-16"


def bars5(points):
    out = []
    for i, (h, l, c, v) in enumerate(points):
        mins = 9 * 60 + 30 + 5 * i
        out.append({"time": f"{DAY}T{mins // 60:02d}:{mins % 60:02d}:00", "open": c, "high": h, "low": l,
                    "close": c, "volume": v, "vwap": None})
    return out


def chain(price):
    out = []
    for k in range(int(price) - 5, int(price) + 6):
        d = max(0.02, min(0.98, 0.5 - (k - price) * 0.12))
        call_mid = max(0.03, (price - k) + 0.45) if k < price else max(0.03, 0.45 - 0.18 * (k - price))
        out.append(OptionQuote(f"SPY{k}C", "call", float(k), DAY, round(call_mid - 0.01, 2), round(call_mid + 0.01, 2),
                               5000, 2000, d, -0.5, 0.01, 0.1, 0.15))
    return out


def test_orb_bull_break_needs_both_trends_up():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    now = dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET)
    t, why = strats.build_zerodte("SPY", 601.0, bars, True, True, chain(601.0), DAY, 49.0, now)
    assert t is not None, why
    assert t["structure"] == "bull_call" and t["sleeve"] == "zerodte" and t["qty"] == int(49.0 // (t["natural"] * 100))
    assert t["legs"]["short"] - t["legs"]["long"] == 1.0
    assert t["price"] <= 0.60 and t["max_loss"] <= 49.0
    assert t["exit_dte"] == -1 and t["target_at"] > -t["stop_at"]      # no +50% cap any more
    t, why = strats.build_zerodte("SPY", 601.0, bars, False, True, chain(601.0), DAY, 49.0, now)
    assert t is None and "daily trend is down" in why
    t, why = strats.build_zerodte("SPY", 601.0, bars, True, False, chain(601.0), DAY, 49.0, now)
    assert t is None and "15-minute trend is down" in why
    t, why = strats.build_zerodte("SPY", 601.0, bars, None, True, chain(601.0), DAY, 49.0, now)
    assert t is None and "history" in why


def test_orb_waits_inside_range_and_outside_window():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 7)
    t, why = strats.build_zerodte("SPY", 600.2, bars, True, True, chain(600.2), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET))
    assert t is None and "range" in why
    t, why = strats.build_zerodte("SPY", 601.0, bars, True, True, chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 15, 10, tzinfo=ET))
    assert t is None and "3:00 PM" in why
    t, why = strats.build_zerodte("QQQ", 601.0, bars, True, True, chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 11, 45, tzinfo=ET))
    assert t is None and "11:30 AM" in why
    broke = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    t, why = strats.build_zerodte("SPY", 601.0, broke, True, True, chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 13, 45, tzinfo=ET))
    assert t is not None, why                                     # SPY's window runs to 3:00


def test_orb_needs_a_closed_bar_past_the_range():
    # 10:00 bar still forming at 10:03 with the price above the range: no trade yet
    forming = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    t, why = strats.build_zerodte("SPY", 601.0, forming, True, True, chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 10, 3, tzinfo=ET))
    assert t is None and "No 5-minute close" in why
    # closed above, but the price has fallen back inside: no trade (the Dec 23 QQQ wick)
    t, why = strats.build_zerodte("SPY", 600.2, forming, True, True, chain(600.2), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 10, 6, tzinfo=ET))
    assert t is None and "back inside" in why
    t, why = strats.build_zerodte("SPY", 601.0, forming, True, True, chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 10, 6, tzinfo=ET))
    assert t is not None, why


def test_orb_levels_stop_half_no_target():
    lv = levels("bull_call", 0.40, qty=1, width=1.0, sleeve="zerodte")
    assert lv["stop_at"] == -20.0 and lv["target_at"] == 57.0 and lv["exit_dte"] == -1


def test_trend_helpers():
    daily = [{"date": f"2026-11-{d:02d}", "close": 100 + d} for d in range(1, 26)]
    assert strats.daily_trend(daily, "2026-12-01") is True
    assert strats.daily_trend(daily[:10], "2026-12-01") is None
    down = [{"date": f"2026-11-{d:02d}", "close": 200 - d} for d in range(1, 26)]
    assert strats.daily_trend(down, "2026-12-01") is False
    # 15-minute: a steady rise, the bar still forming at 10:40 doesn't count
    bars = []
    for day in ("2026-12-14", "2026-12-15", "2026-12-16"):
        for k in range(26):
            m = 9 * 60 + 30 + 15 * k
            bars.append({"time": f"{day}T{m // 60:02d}:{m % 60:02d}:00", "close": 500 + len(bars) * 0.1})
    now = dt.datetime(2026, 12, 16, 10, 40, tzinfo=ET)
    assert strats.m15_trend(bars, now) is True
    assert strats.m15_trend(bars[:10], now) is None


def test_swing_signal_and_ticket():
    up = [100 + i * 0.2 for i in range(230)]
    dip = up[:-3] + [up[-3] - 3, up[-3] - 6, up[-3] - 8]
    sig, why = strats.swing_signal(dip)
    assert sig == "dip", why
    sig, why = strats.swing_signal(up)
    assert sig == "breakout", why
    down = [200 - i * 0.2 for i in range(230)]
    assert strats.swing_signal(down)[0] is None
    price = up[-1]
    ch = []
    for k in range(int(price) - 6, int(price) + 7):
        mid = max(0.05, (price - k) + 2.0) if k < price else max(0.05, 2.0 - 0.5 * (k - price))
        ch.append(OptionQuote(f"SPY{k}C", "call", float(k), "2027-02-01", round(mid - 0.02, 2), round(mid + 0.02, 2),
                              5000, 2000, 0.5, 0.01, -0.01, 0.1, 0.2))
    t, why = strats.build_swing("SPY", price, up, ch, "2027-02-01", 45, 175.0, dt.date(2026, 12, 17))
    assert t is not None, why
    assert t["sleeve"] == "swing" and t["structure"] == "bull_call"
    assert 2.0 <= t["width"] <= 6.0 and t["legs"]["long"] < price < t["legs"]["short"]
    assert t["stop_at"] == -round(t["max_loss"] / 2, 2) and t["hold_until"] == "2027-01-14"
    t, why = strats.build_swing("SPY", price, up, ch, "2027-02-01", 45, 50.0, dt.date(2026, 12, 17))
    assert t is None and "cap" in why


def test_credit_stop_is_one_times_credit():
    lv = levels("bull_put", 0.30, qty=1, width=1.0)
    assert lv["stop_at"] == -30.0 and lv["target_at"] == 15.0


def test_bear_call_signal_and_ticket():
    down = [300 - i * 0.3 for i in range(230)]
    pop = down[:-3] + [down[-3] + 2, down[-3] + 4, down[-3] + 6]
    sig, why = strats.bear_signal(pop)
    assert sig == "overbought", why
    assert strats.bear_signal(down)[0] is None                      # not overbought
    assert strats.bear_signal([100 + i * 0.2 for i in range(230)])[0] is None   # uptrend
    price = pop[-1]
    ch = []
    for k in range(int(price) - 3, int(price) + 15):
        dist = k - price
        delta = max(0.02, 0.5 - dist * 0.04) if dist > 0 else 0.6
        mid = max(0.03, 2.0 - dist * 0.17)
        ch.append(OptionQuote(f"IWM{k}C", "call", float(k), "2027-01-16", round(mid - 0.01, 2), round(mid + 0.01, 2),
                              5000, 2000, delta, -0.01, 0.1, 0.02, 0.25))
    t, why = strats.build_bearcall("IWM", price, pop, ch, "2027-01-16", 30, 95.0, dt.date(2026, 12, 17))
    assert t is not None, why
    assert t["structure"] == "bear_call" and t["sleeve"] == "credit" and t["kind"] == "credit"
    assert t["legs"]["long_call"] - t["legs"]["short_call"] == 1.0 and t["legs"]["short_call"] > price
    assert t["max_loss"] <= 95.0 and t["exit_dte"] == 7 and t["hold_until"] == "2027-01-07"
    assert t["stop_at"] == -round(t["price"] * 100 * t["qty"], 2)     # stop at a loss equal to the credit


def test_orb_long_buys_one_option_on_the_same_signal():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    now = dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET)
    spread, why = strats.build_zerodte("SPY", 601.0, bars, True, True, chain(601.0), DAY, 49.0, now)
    assert spread, why
    t, why = strats.build_orb_long(spread, 601.0, chain(601.0), 150.0)
    assert t is not None, why
    assert t["sleeve"] == "orblong" and t["structure"] == "long_call" and t["qty"] >= 1
    assert t["legs"]["strike"] >= 601 and t["natural"] * 100 * t["qty"] <= 150
    assert t["stop_at"] == -round(t["max_loss"] / 2, 2) and t["exit_dte"] == -1 and t["target_at"] > 10 * t["max_loss"]
    t, why = strats.build_orb_long(spread, 601.0, chain(601.0), 1.0)
    assert t is None


def test_lev3x_buys_the_3x_etf_on_the_signal():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    now = dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET)
    spread, why = strats.build_zerodte("SPY", 601.0, bars, True, True, chain(601.0), DAY, 49.0, now)
    t, why = strats.build_lev3x(spread, {"bid": 99.98, "ask": 100.0, "last": 99.99}, 456.0, 300.0, now.date())
    assert t is not None, why
    assert t["ticker"] == "UPRO" and t["signal_ticker"] == "SPY" and t["structure"] == "stock"
    assert t["shares"] == 2 and t["stop_price"] == 97.0 and t["max_loss"] == 6.0
    bear = dict(spread, direction="bearish")
    t, _ = strats.build_lev3x(bear, {"bid": 49.99, "ask": 50.0, "last": 50.0}, 456.0, 300.0, now.date())
    assert t["ticker"] == "SPXU" and t["shares"] == 4
    t, why = strats.build_lev3x(spread, {"bid": 99.0, "ask": 100.0}, 456.0, 300.0, now.date())
    assert t is None and "too wide" in why


def test_orb_long_levels_survive_the_fill_reprice():
    # paper fills recompute levels from the sleeve; the same-day call must keep its 3:30 exit
    lv = levels("long_call", 0.51, qty=1, sleeve="orblong")
    assert lv["exit_dte"] == -1 and lv["stop_at"] == -25.5 and lv["target_at"] == 1020.0


def test_half_day_moves_the_end_of_day_times():
    from agent import session
    try:
        session.set_close("13:00")
        assert session.at(15, 30) == (12, 30) and session.label(15, 30) == "12:30 PM"
        assert strats.zdte_window("SPY") == ((10, 0), (12, 0)) and strats.zdte_window("QQQ") == ((10, 0), (11, 30))
    finally:
        session.set_close("16:00")
    assert strats.zdte_window("SPY") == ((10, 0), (15, 0))


def test_spy_orb_stop_is_30_pct_qqq_50():
    assert levels("bull_call", 0.40, qty=1, width=1.0, sleeve="zerodte", ticker="SPY")["stop_at"] == -12.0
    assert levels("bull_call", 0.40, qty=1, width=1.0, sleeve="zerodte", ticker="QQQ")["stop_at"] == -20.0


def test_orb_long_sells_half_at_50_pct():
    from agent import ladder
    from types import SimpleNamespace as N
    two = N(tp_stage=0, max_loss=180.0, qty=2, shares=None, structure="long_call", orig_qty=None,
            label=lambda: "SPY 739 call")
    assert ladder.orb_long_step(two, 80.0) == ({}, [], [])
    upd, sells, _ = ladder.orb_long_step(two, 95.0)
    assert [(s.qty, s.stage) for s in sells] == [(1, 1)] and upd["qty"] == 1 and upd["stop_at"] == 0.0
    one = N(tp_stage=0, max_loss=89.0, qty=1, shares=None, structure="long_call", orig_qty=None,
            label=lambda: "SPY 739 call")
    upd, sells, _ = ladder.orb_long_step(one, 45.0)
    assert sells == [] and upd["target_at"] == 44.5            # the normal target exit sells it whole
