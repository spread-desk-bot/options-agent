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


def test_zerodte_bull_break_builds_a_small_debit_spread():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 6 + [(601.2, 600.4, 601.0, 1.5e6)])
    now = dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET)
    t, why = strats.build_zerodte("SPY", 601.0, bars, "bullish", chain(601.0), DAY, 49.0, now)
    assert t is not None, why
    assert t["structure"] == "bull_call" and t["sleeve"] == "zerodte"
    assert t["legs"]["short"] - t["legs"]["long"] == 1.0
    assert t["price"] <= 0.60 and t["max_loss"] <= 49.0
    assert t["exit_dte"] == -1 and t["target_at"] == -t["stop_at"]


def test_zerodte_waits_inside_range_and_outside_window():
    bars = bars5([(600.5, 599.0, 600.0, 1e6)] * 7)
    t, why = strats.build_zerodte("SPY", 600.2, bars, "bullish", chain(600.2), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 10, 10, tzinfo=ET))
    assert t is None and "range" in why
    t, why = strats.build_zerodte("SPY", 601.0, bars, "bullish", chain(601.0), DAY, 49.0,
                                  dt.datetime(2026, 12, 16, 14, 0, tzinfo=ET))
    assert t is None and "window" in why


def test_zerodte_levels_have_no_dte_exit():
    lv = levels("bull_call", 0.40, qty=1, width=1.0, sleeve="zerodte")
    assert lv["stop_at"] == -20.0 and lv["target_at"] == 20.0 and lv["exit_dte"] == -1


def test_credit_stop_is_one_times_credit():
    lv = levels("bull_put", 0.30, qty=1, width=1.0)
    assert lv["stop_at"] == -30.0 and lv["target_at"] == 15.0
