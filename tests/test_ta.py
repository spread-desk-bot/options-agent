import datetime as dt
import math

from agent import ta


def mk(closes, vol=1_000_000, wick=0.01):
    out = []
    d = dt.date(2026, 1, 1)
    prev = closes[0]
    for c in closes:
        o = prev
        out.append({"date": d.isoformat(), "open": o, "close": c, "high": max(o, c) * (1 + wick),
                    "low": min(o, c) * (1 - wick), "volume": vol})
        prev = c
        d += dt.timedelta(days=1)
    return out


def trend(n=260, start=50.0, step=0.12, wiggle=1.2, period=9):
    return [start + step * i + wiggle * math.sin(i / period * 2 * math.pi) for i in range(n)]


def test_uptrend_reads_bullish():
    bars = mk(trend(n=261))
    spy = mk(trend(n=261, step=0.02))
    t = ta.analyze(bars, spy, rel_volume=1.5)
    assert t["bias"] == "bullish", t
    assert t["bull"] >= ta.BIAS_MIN and t["bull"] - t["bear"] >= ta.BIAS_EDGE
    names = {f["factor"] for f in t["factors"] if f["bull"] > 0}
    assert "Long-term (200-day)" in names and "Relative strength vs SPY" in names


def test_uptrend_never_scores_bearish():
    for n in range(255, 272):  # every phase of the wiggle, pullbacks included
        t = ta.analyze(mk(trend(n=n)), mk(trend(n=n, step=0.02)), rel_volume=1.5)
        assert t["bull"] >= t["bear"] + 2 and t["bias"] != "bearish"


def test_downtrend_reads_bearish():
    bars = mk(trend(n=261, start=120.0, step=-0.12))
    t = ta.analyze(bars, mk(trend(n=261, step=0.02)), rel_volume=1.5)
    assert t["bias"] == "bearish", t


def test_range_reads_neutral():
    import random
    rnd, closes = random.Random(1), [100.0]
    for _ in range(259):  # mean-reverting noise around 100
        closes.append(100 + 0.7 * (closes[-1] - 100) + rnd.uniform(-1, 1))
    t = ta.analyze(mk(closes, wick=0.006), None, rel_volume=1.0)
    assert t["bias"] == "neutral", t
    assert t["adx"] < 20


def test_rsi_extremes_and_values():
    assert ta.rsi([float(i) for i in range(1, 40)]) == 100.0
    r = ta.rsi([100 + (1 if i % 2 else -1) for i in range(60)])
    assert 40 < r < 60


def test_candles():
    base = [{"open": 10, "close": 9.5, "high": 10.1, "low": 9.4, "volume": 1}]
    eng = base + [{"open": 9.4, "close": 10.2, "high": 10.3, "low": 9.3, "volume": 1}]
    assert ta.candle(eng) == "bullish engulfing"
    ham = base + [{"open": 9.6, "close": 9.7, "high": 9.72, "low": 9.0, "volume": 1}]
    assert ta.candle(ham) == "hammer"
    star = base + [{"open": 9.6, "close": 9.5, "high": 10.3, "low": 9.48, "volume": 1}]
    assert ta.candle(star) == "shooting star"


def test_liquidity_sweep():
    closes = [100 + 0.5 * math.sin(i) for i in range(30)]
    bars = mk(closes, wick=0.002)
    low20 = min(b["low"] for b in bars[-21:-1])
    bars[-1] = {**bars[-1], "low": low20 - 1, "close": low20 + 0.5, "open": low20 + 0.2, "high": low20 + 0.8}
    assert ta.sweep(bars) == "bullish"


def test_extension_penalty_blocks_chasing():
    closes = [50.0] * 230 + [50 + 2.5 * i for i in range(1, 31)]  # vertical move
    t = ta.analyze(mk(closes), None, rel_volume=2.0)
    assert any(f["factor"] in ("Extension", "RSI overbought") and f["bull"] < 0 for f in t["factors"])


def test_bad_bars_are_ignored():
    closes = trend(n=261)
    bars = mk(closes)
    bars[100] = {**bars[100], "high": float("nan"), "low": float("nan")}
    t = ta.analyze(bars, None, rel_volume=1.0)
    assert t["adx"] is None or math.isfinite(t["adx"])


def test_tradier_drops_nan_days():
    from agent.tradier import _finite_bar
    assert _finite_bar({"open": 1, "high": 2, "low": 0.5, "close": 1.5})
    assert not _finite_bar({"open": 1, "high": "NaN", "low": 0.5, "close": 1.5})
    assert not _finite_bar({"open": 1, "high": 2, "low": 0.5})
