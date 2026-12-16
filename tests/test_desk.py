"""Offline tests: no network, fake market data."""
import datetime as dt
import math
import os
import tempfile

import pytest

os.environ["AGENT_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["AGENT_STATE"] = os.path.join(tempfile.mkdtemp(), "state.json")

from agent import analyst, indicators, risk, scanner  # noqa: E402
from agent.journal import Journal  # noqa: E402
from agent.telegram import parse  # noqa: E402
from agent.tradier import OptionQuote  # noqa: E402

TODAY = dt.date(2026, 12, 7)


def make_bars(n=300, start=180.0, drift=0.25, wiggle=3.0):
    bars, d = [], TODAY - dt.timedelta(days=int(n * 1.45))
    price = start
    i = 0
    while len(bars) < n:
        d += dt.timedelta(days=1)
        if d.weekday() >= 5:
            continue
        i += 1
        price = start + drift * i + wiggle * math.sin(i / 6)
        bars.append({"date": d.isoformat(), "open": price - 0.5, "high": price + 1.5,
                     "low": price - 1.5, "close": price, "volume": 5_000_000})
    return bars


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def make_chain(price, exp, iv=0.30, dte=38, oi=500, half_spread=0.02):
    t = dte / 365
    chain = []
    k = round(price * 0.7)
    while k <= price * 1.3:
        d1 = (math.log(price / k) + 0.5 * iv * iv * t) / (iv * math.sqrt(t))
        d2 = d1 - iv * math.sqrt(t)
        call = price * norm_cdf(d1) - k * norm_cdf(d2)
        put = call - price + k
        for kind, val, delta in (("call", call, norm_cdf(d1)), ("put", put, norm_cdf(d1) - 1)):
            val = max(val, 0.01)
            chain.append(OptionQuote(f"X{kind}{k}", kind, float(k), exp, round(val - half_spread, 2),
                                     round(val + half_spread, 2), oi, 100, round(delta, 3),
                                     round(-val / dte, 4), round(val * 0.08, 4), 0.01, iv))
        k += 1
    return chain


class FakeMD:
    def __init__(self, bars, iv=0.30):
        self.bars = bars
        self.iv = iv
        self.exp = (TODAY + dt.timedelta(days=38)).isoformat()

    def daily_history(self, t):
        return self.bars

    def expirations(self, t):
        return [(TODAY + dt.timedelta(days=d)).isoformat() for d in (10, 24, 38, 66)]

    def chain(self, t, e):
        return make_chain(self.bars[-1]["close"], e, self.iv)

    def next_earnings(self, t):
        return None

    def quotes(self, syms):
        return {s: {"last": self.bars[-1]["close"]} for s in syms}


@pytest.fixture
def journal():
    return Journal(os.path.join(tempfile.mkdtemp(), "j.db"))


def test_pick_expiration_prefers_38_dte():
    exps = [(TODAY + dt.timedelta(days=d)).isoformat() for d in (10, 31, 38, 44, 60)]
    e, dte = scanner.pick_expiration(exps, TODAY)
    assert dte == 38


def test_trend_and_levels():
    bars = make_bars()
    assert indicators.trend_bias(bars) == "bullish"
    s, r = indicators.htf_levels(bars, bars[-1]["close"])
    assert s is not None and s < bars[-1]["close"]


def test_scan_and_ticket_respect_rules(journal):
    md = FakeMD(make_bars(), iv=0.35)
    c = scanner.scan_ticker(md, journal, "IWM", TODAY)
    assert c.ta and c.ta["bull"] > c.ta["bear"]  # synthetic uptrend leans bullish
    # This test checks the spread builder, so set a clean bullish read and a tradeable IV rank
    c.bias, c.structure, c.ta = "bullish", "bull_put", {}
    c.iv_rank, c.status = 60.0, "ready"
    t, why = analyst.build_ticket(c, cap=110)
    assert t is not None, why
    assert t["max_loss"] <= 110
    assert t["legs"]["short_put"] <= c.support
    assert t["legs"]["short_put"] <= c.price - 0.6 * c.expected_move
    assert t["credit_mid"] / t["width"] >= 0.25
    assert t["stop_at"] == -round(min(t["credit_mid"] * 100 * t["qty"], 0.5 * t["max_loss"]), 2)
    assert t["greeks"]["theta"] > 0 and t["greeks"]["vega"] < 0


def test_single_stock_with_unknown_earnings_is_blocked(journal):
    md = FakeMD(make_bars(), iv=0.35)
    c = scanner.scan_ticker(md, journal, "NVDA", TODAY)
    assert c.status == "blocked" and "Earnings" in c.note


def _ticket(**kw):
    t = {"ticker": "QQQ", "sector": "index", "direction": "bullish", "structure": "bull_put",
         "expiration": "2027-01-15", "max_loss": 69, "earnings": "none", "reason": "test"}
    t.update(kw)
    return t


def test_gate_blocks_third_position_and_correlation(journal):
    a = journal.add_position(ticker="IWM", structure="bull_put", direction="bullish", sector="index",
                             expiration="2027-01-08", short_put=213, long_put=212, credit=0.32, qty=1, max_loss=68)
    opens = journal.open_positions()
    checks = risk.gate(_ticket(), opens, 548)
    by = {c["check"][:2]: c["passed"] for c in checks}
    assert by["1."] is True
    assert by["3."] is False  # IWM and QQQ are both index + bullish
    journal.add_position(ticker="PLTR", structure="bear_call", direction="bearish", sector="ai_software",
                         expiration="2027-01-15", short_call=205, long_call=206, credit=0.36, qty=1, max_loss=64)
    checks = risk.gate(_ticket(sector="financials", ticker="XLF"), journal.open_positions(), 548)
    assert checks[0]["passed"] is False
    assert a == 1


def test_gate_cap_and_earnings():
    checks = risk.gate(_ticket(max_loss=120, ticker="AMD", sector="semis", earnings="2027-01-10"), [], 500)
    by = {c["check"][:2]: c["passed"] for c in checks}
    assert by["2."] is False  # 120 > 100 cap
    assert by["4."] is False  # earnings before expiration


def test_position_stop_target_and_dte(journal):
    pid = journal.add_position(ticker="IWM", structure="bull_put", direction="bullish", sector="index",
                               expiration=(TODAY + dt.timedelta(days=30)).isoformat(),
                               short_put=213, long_put=212, credit=0.32, qty=1, max_loss=68)
    p = journal.open_positions()[0]
    exp = p.expiration

    def chain_with(short_mid, long_mid):
        return [OptionQuote("s", "put", 213, exp, short_mid - .01, short_mid + .01, 100, 1, -.2, -.02, .1, 0, .3),
                OptionQuote("l", "put", 212, exp, long_mid - .01, long_mid + .01, 100, 1, -.15, -.02, .1, 0, .3)]

    win = risk.check_position(p, 225, chain_with(0.20, 0.04), "none", TODAY)
    assert win.pnl == 16.0 and any(k == "target" for k, _ in win.alerts)
    lose = risk.check_position(p, 214, chain_with(0.90, 0.24), "none", TODAY)
    assert lose.pnl == -34.0 and any(k == "stop" for k, _ in lose.alerts)
    near = risk.check_position(p, 225, chain_with(0.30, 0.05), "none", TODAY + dt.timedelta(days=10))
    assert any(k == "dte" for k, _ in near.alerts)
    assert pid == 1


def test_journal_realized_and_equity(journal):
    pid = journal.add_position(ticker="SPY", structure="bull_put", direction="bullish", sector="index",
                               expiration="2027-01-15", short_put=560, long_put=559, credit=0.33, qty=1, max_loss=67)
    assert journal.close_position(pid, 0.16) == 17.0
    journal.add_cashflow(100, "deposit")
    assert journal.book_equity() == 617.0
    assert journal.stats()["win_rate"] == 100.0


def test_parse_commands():
    f = parse("filled IWM 213/212 put 0.32")
    assert f["cmd"] == "fill" and f["legs"] == {"short_put": 213, "long_put": 212} and f["qty"] == 1
    c = parse("filled PLTR 205/206 call 0.36 x2 2027-01-15")
    assert c["legs"] == {"short_call": 205, "long_call": 206} and c["qty"] == 2 and c["expiration"] == "2027-01-15"
    ic = parse("filled SPY condor 560/555/590/595 1.10")
    assert ic["legs"] == {"long_put": 555, "short_put": 560, "short_call": 590, "long_call": 595}
    assert parse("closed IWM 0.16") == {"cmd": "close", "id": None, "ticker": "IWM", "debit": 0.16}
    assert parse("closed 3 0.16")["id"] == 3
    assert parse("deposit $100")["amount"] == 100
    assert parse("qqq") == {"cmd": "ticker", "ticker": "QQQ"}
    assert parse("status")["cmd"] == "status"


def test_schedule_window():
    from zoneinfo import ZoneInfo

    from agent.main import in_window
    et = ZoneInfo("America/New_York")
    assert in_window("premarket", dt.datetime(2026, 12, 7, 8, 40, tzinfo=et))
    assert not in_window("premarket", dt.datetime(2026, 12, 7, 7, 40, tzinfo=et))
    assert in_window("close", dt.datetime(2026, 12, 7, 17, 25, tzinfo=et))


def test_condor_only_for_sideways_charts():
    assert scanner.choose_structure("neutral", 60) == "iron_condor"
    assert scanner.choose_structure("mixed", 90) is None
    assert scanner.choose_structure("neutral", 40) is None


def test_due_slot_catches_up_late_runs():
    import datetime as dt
    from agent.main import due_slot, ET
    d = lambda h, m: dt.datetime(2026, 12, 14, h, m, tzinfo=ET)
    assert due_slot(d(7, 40)) is None
    assert due_slot(d(8, 30)) == "premarket"
    assert due_slot(d(11, 50)) == "premarket"   # hours late still counts
    assert due_slot(d(12, 20)) == "lunch"
    assert due_slot(d(15, 59)) == "lunch"
    assert due_slot(d(16, 15)) == "close"        # 20 minutes early is allowed
    assert due_slot(d(21, 0)) == "close"


def test_live_scan_sends_each_new_setup_once(journal, monkeypatch, tmp_path):
    import agent.main as m
    sent = []

    class TG:
        enabled = False
        def send(self, text): sent.append(text)

    class Sec:
        finnhub_key = ""

    desk = object.__new__(m.Desk)
    desk.j, desk.tg, desk.sec, desk.paper, desk.md = journal, TG(), Sec(), None, object()
    desk.mode = "alerts"
    ticket = {"ticker": "XLF", "structure": "bull_put", "direction": "bullish", "sector": "Financials",
              "expiration": "2027-01-15", "max_loss": 80, "sleeve": "credit", "price": 0.25, "width": 1,
              "order_legs": [{"occ": "XLF270115P00048000"}, {"occ": "XLF270115P00047000"}]}
    monkeypatch.setattr(m, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(m.scanner, "scan", lambda *a, **k: [])
    monkeypatch.setattr(m.momentum, "scan", lambda *a, **k: ([], []))
    monkeypatch.setattr(desk, "handle_messages", lambda: None)
    monkeypatch.setattr(desk, "build_tickets", lambda *a, **k: [(dict(ticket), [], "proposed")])
    monkeypatch.setattr(m.analyst, "ticket_text", lambda t: f"{t['ticker']} ticket")
    desk.live_scan()
    desk.live_scan()
    assert len(sent) == 1 and "XLF ticket" in sent[0]


def test_live_scan_skips_momentum_on_delayed_data(journal, monkeypatch, tmp_path):
    import agent.main as m
    sent = []

    class TG:
        enabled = False
        def send(self, text): sent.append(text)

    class Sec:
        finnhub_key = ""

    class MD:
        env = "sandbox"

    desk = object.__new__(m.Desk)
    desk.j, desk.tg, desk.sec, desk.paper, desk.md = journal, TG(), Sec(), None, MD()
    desk.mode = "alerts"
    ticket = {"ticker": "UCAR", "structure": "stock", "direction": "bullish", "sector": "Momentum",
              "max_loss": 11, "sleeve": "momentum", "price": 3.37, "shares": 37}
    monkeypatch.setattr(m, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(m.scanner, "scan", lambda *a, **k: [])
    monkeypatch.setattr(m.momentum, "scan", lambda *a, **k: ([], []))
    monkeypatch.setattr(desk, "handle_messages", lambda: None)
    monkeypatch.setattr(desk, "build_tickets", lambda *a, **k: [(dict(ticket), [], "proposed")])
    desk.live_scan()
    assert sent == []


def test_live_data_token_can_only_read_market_data():
    from agent.tradier import Tradier, TradierError

    class Boom:
        headers = {}
        def get(self, *a, **k): raise AssertionError("no request should be sent")
        def request(self, *a, **k): raise AssertionError("no request should be sent")

    t = Tradier("x", "production", session=Boom(), data_only=True)
    for call in (lambda: t.account_id(),
                 lambda: t.place_equity("acct", "SPY", "buy", 1, 1.0),
                 lambda: t.cancel_order("acct", "1"),
                 lambda: t.get_order("acct", "1")):
        with pytest.raises(TradierError):
            call()


def test_fast_check_is_quiet_and_builds_the_intraday_series(journal, monkeypatch, tmp_path):
    import json
    import agent.main as m
    sent = []

    class TG:
        enabled = False
        def send(self, text): sent.append(text)

    class Sec:
        finnhub_key = ""

    desk = object.__new__(m.Desk)
    desk.j, desk.tg, desk.sec, desk.paper, desk.md = journal, TG(), Sec(), None, object()
    desk.mode = "alerts"
    desk._changes0 = journal.db.total_changes
    monkeypatch.setattr(m, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(m, "DB_PATH", str(tmp_path / "agent.db"))
    monkeypatch.setattr(desk, "handle_messages", lambda: None)
    monkeypatch.setattr(desk, "zerodte_tickets", lambda *a, **k: [])
    monkeypatch.setattr(m.momentum, "fast_breakouts", lambda *a, **k: [])
    desk.fast_check()
    desk.mark_changes()
    st = json.load(open(tmp_path / "state.json"))
    assert sent == [] and st["equity_intraday"]["points"]
    assert not (tmp_path / ".commit").exists()  # nothing happened, so no journal commit


def test_telegram_outage_never_stops_the_bot_and_messages_wait(journal):
    import agent.main as m
    sent, down = [], {"v": True}

    class TG:
        enabled = True
        def send(self, text):
            if down["v"]:
                raise ConnectionError("Connection reset by peer")
            sent.append(text)
        def my_messages(self, offset):
            if down["v"]:
                raise ConnectionError("Connection reset by peer")
            return [], offset

    desk = object.__new__(m.Desk)
    desk.j, desk.tg = journal, TG()
    desk.notify("TARGET HIT on SPY")
    desk.handle_messages()           # no exception
    assert sent == []
    down["v"] = False
    desk2 = object.__new__(m.Desk)
    desk2.j, desk2.tg = journal, TG()
    desk2.handle_messages()
    assert sent and "TARGET HIT on SPY" in sent[0] and "Delayed" in sent[0]
