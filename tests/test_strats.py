"""Debit spreads, butterflies and calls/puts on a synthetic chain."""
import datetime as dt
import math
import os
import tempfile

os.environ.setdefault("AGENT_DB", os.path.join(tempfile.mkdtemp(), "s.db"))

from agent import risk, strats  # noqa: E402
from agent.scanner import Candidate  # noqa: E402
from agent.tradier import OptionQuote  # noqa: E402

EXP = (dt.date.today() + dt.timedelta(days=38)).isoformat()


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def chain(price=100.0, iv=0.30, dte=38, step=1.0, half=0.02, oi=500, vol=100):
    t = dte / 365
    out = []
    k = round(price * 0.7)
    while k <= price * 1.3:
        d1 = (math.log(price / k) + 0.5 * iv * iv * t) / (iv * math.sqrt(t))
        d2 = d1 - iv * math.sqrt(t)
        call = price * ncdf(d1) - k * ncdf(d2)
        put = call - price + k
        for kind, val, delta in (("call", call, ncdf(d1)), ("put", put, ncdf(d1) - 1)):
            val = max(val, 0.03)
            out.append(OptionQuote(f"X{kind[0].upper()}{k:g}", kind, float(k), EXP, round(val - half, 2),
                                   round(val + half, 2), oi, vol, round(delta, 3), round(-val / dte, 4),
                                   round(val * 0.08, 4), 0.01, iv))
        k += step
    return out


def cand(bias, ivr, rvol, price=100.0, iv=0.30, **kw):
    em = price * iv * math.sqrt(38 / 365)
    base = dict(ticker="TEST", sector="tech", price=price, bias=bias, support=price - 6, resistance=price + 6,
                expiration=EXP, dte=38, atm_iv=iv, iv_rank=ivr, iv_rank_source="IV", expected_move=em,
                earnings="none", structure=None, status="watch", note="", chain=chain(price, iv, **kw),
                avg_volume=5e6, rel_volume=rvol)
    return Candidate(**base)


def test_bull_call_debit_spread():
    t, why = strats.build_debit(cand("bullish", 25, 2.0, price=40.0), cap=50)
    assert t, why
    assert t["structure"] == "bull_call" and t["sleeve"] == "debit"
    assert t["legs"]["short"] > t["legs"]["long"]
    assert t["price"] <= 0.5 * t["width"]          # reward at least equal to risk
    assert t["max_loss"] <= 50
    assert t["stop_at"] < 0 < t["target_at"]
    assert [x["side"] for x in t["order_legs"]] == ["long", "short"]


def test_debit_needs_volume_and_cheap_iv():
    assert strats.build_debit(cand("bullish", 25, 1.0), 50)[0] is None   # volume not above normal
    t, why = strats.build_debit(cand("bullish", 70, 2.0), 50)
    assert t is None and "IV rank" in why


def test_bear_put_debit_spread():
    t, why = strats.build_debit(cand("bearish", 25, 2.0, price=40.0), cap=50)
    assert t, why
    assert t["structure"] == "bear_put" and t["legs"]["short"] < t["legs"]["long"]


def test_butterfly():
    t, why = strats.build_butterfly(cand("neutral", 45, 1.0), cap=50)
    assert t, why
    L = t["legs"]
    assert L["center"] - L["lower"] == L["upper"] - L["center"] == t["width"]
    assert t["price"] <= 0.30 * t["width"]
    assert [x["ratio"] for x in t["order_legs"]] == [1, 2, 1]
    assert t["max_loss"] <= 50


def test_long_call_price_and_liquidity():
    t, why = strats.build_long_option(cand("bullish", 25, 2.0, price=12.0, iv=0.45, step=0.5), cap=50)
    assert t, why
    assert t["structure"] == "long_call" and t["natural"] <= 0.50 and t["max_loss"] <= 50
    # wide markets fail the bid/ask rule
    t2, why2 = strats.build_long_option(cand("bullish", 25, 2.0, price=12.0, iv=0.45, step=0.5, half=0.15), cap=50)
    assert t2 is None and "Liquidity" in why2


def test_gate_total_risk_cap():
    class P:
        def __init__(self, ml, sleeve, tk):
            self.max_loss, self.sleeve, self.ticker, self.sector, self.direction = ml, sleeve, tk, "x", "bullish"

        def label(self):
            return self.ticker

    opens = [P(100, "credit", "A"), P(100, "credit", "B"), P(60, "debit", "C")]
    t = {"sleeve": "options", "ticker": "D", "sector": "y", "direction": "bearish", "max_loss": 50,
         "earnings": "none", "expiration": EXP}
    checks = risk.gate(t, opens, 500)
    total = [c for c in checks if c["check"].startswith("7.")][0]
    assert total["passed"] is False  # 300 > 60% of 500


def test_weak_technicals_block_buying_premium():
    c = cand("bullish", 25, 2.0, price=40.0)
    c.ta = {"bull": 4, "bear": 1, "range": 1, "range_max": 5, "factors": [], "range_checks": []}
    t, why = strats.build_debit(c, 50)
    assert t is None and "Technicals" in why
    c.ta["bull"] = 6
    t, why = strats.build_debit(c, 50)
    assert t is not None and t["ta_score"] == 6, why
