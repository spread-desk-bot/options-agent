import datetime as dt

from agent import momentum as M


def q(**kw):
    base = {"symbol": "ABCD", "type": "stock", "last": 3.10, "volume": 6_000_000, "average_volume": 1_000_000,
            "high": 3.15, "low": 2.70, "bid": 3.09, "ask": 3.10, "change_percentage": 18.0}
    base.update(kw)
    return base


def bars(n=60, start=2.0, end=3.1, wiggle=0.12):
    """A realistic uptrend with pullbacks, ending on a strong up day."""
    import math
    out, prev = [], start
    for i in range(n):
        c = start + (end - start) * i / (n - 1) + wiggle * math.sin(i / 1.6)
        out.append({"date": (dt.date(2026, 10, 1) + dt.timedelta(days=i)).isoformat(), "open": prev, "close": c,
                    "high": max(prev, c) * 1.01, "low": min(prev, c) * 0.99, "volume": 1_000_000})
        prev = c
    out[-1]["close"] = max(out[-1]["close"], out[-2]["close"] * 1.02)
    out[-1]["high"] = out[-1]["close"] * 1.005
    return out


def test_screen_passes_and_fails():
    ok, why, nums = M.screen_quote(q())
    assert ok, why
    assert nums["rel_volume"] == 6.0 and nums["dollar_volume"] == 18_600_000
    assert not M.screen_quote(q(volume=2_000_000))[0]                  # only 2x volume
    assert not M.screen_quote(q(last=0.80))[0]                         # under $1
    assert not M.screen_quote(q(bid=2.95))[0]                          # wide stock spread
    assert not M.screen_quote(q(low=2.0, high=4.0))[0]                 # faded off the highs
    assert not M.screen_quote(q(volume=1_500_000, average_volume=400_000))[0]  # under $5M traded


def test_ticket_sizing_and_stop():
    _, _, nums = M.screen_quote(q())
    t, why = M.build_ticket(nums, bars(), 500, "none", today=dt.date(2026, 12, 11))
    assert t, why
    assert t["stop_price"] < t["price"]
    risk = t["price"] - t["stop_price"]
    assert 0.04 <= risk / t["price"] <= 0.10 + 1e-9
    assert t["max_loss"] <= 25.0 + 1e-6               # 5% of $500
    assert t["shares"] * t["price"] <= 125.0 + 1e-6   # 25% of $500 position cap
    assert abs((t["target_price"] - t["price"]) - 2 * risk) < 0.02


def test_ticket_blocks_earnings_and_weak_chart():
    _, _, nums = M.screen_quote(q())
    t, why = M.build_ticket(nums, bars(), 500, "2026-12-15", today=dt.date(2026, 12, 11))
    assert t is None and "Earnings" in why
    t, why = M.build_ticket(nums, bars(start=5.0, end=3.1, wiggle=0.0), 500, "none", today=dt.date(2026, 12, 11))
    assert t is None and "20-day" in why


def _bars5(points):
    out = []
    for i, (h, l, c, v) in enumerate(points):
        mins = 9 * 60 + 30 + 5 * i
        out.append({"time": f"2026-12-16T{mins // 60:02d}:{mins % 60:02d}:00", "open": c, "high": h, "low": l,
                    "close": c, "volume": v, "vwap": None})
    return out


def _daily(n=40, start=2.0):
    import datetime as dt
    d0 = dt.date(2026, 10, 1)
    return [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "open": start + 0.01 * i, "high": start + 0.01 * i + 0.05,
             "low": start + 0.01 * i - 0.05, "close": start + 0.01 * i + 0.02, "volume": 1_000_000} for i in range(n)]


def bars_daily():
    return bars()


def test_opening_range_breakout_rules():
    import datetime as dt
    from zoneinfo import ZoneInfo
    from agent import momentum as M
    et = ZoneInfo("America/New_York")
    bars = _bars5([(3.00, 2.80, 2.95, 400_000)] * 6 + [(3.06, 2.98, 3.05, 600_000)])
    name = {"ticker": "ABCD", "source": "Gapped up 8% at the open"}
    q = {"last": 3.05, "average_volume": 2_000_000, "volume": 3_000_000, "bid": 3.04, "ask": 3.05}
    # Before 10:00 the range is still forming
    t, why, _ = M.breakout_ticket(name, q, bars[:4], bars_daily(), 500, "none", dt.datetime(2026, 12, 16, 9, 50, tzinfo=et))
    assert t is None and "forming" in why
    # Clean break above 3.00, above VWAP, hot volume
    now = dt.datetime(2026, 12, 16, 10, 5, tzinfo=et)
    t, why, row = M.breakout_ticket(name, q, bars, bars_daily(), 500, "none", now)
    assert t is not None, why
    assert row["or_high"] == 3.00 and t["stop_price"] <= t["price"] * 0.96 and t["stop_price"] >= t["price"] * 0.90 - 0.01
    assert t["target_price"] > t["price"]
    # Too far past the break: no chase
    q2 = dict(q, last=3.20, bid=3.19, ask=3.20)
    t, why, _ = M.breakout_ticket(name, q2, bars, bars_daily(), 500, "none", now)
    assert t is None and "chasing" in why
    # Not broken yet
    q3 = dict(q, last=2.97, bid=2.96, ask=2.97)
    t, why, _ = M.breakout_ticket(name, q3, bars, bars_daily(), 500, "none", now)
    assert t is None and "Waiting" in why
