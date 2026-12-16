"""Subagent 1: Scanner. Narrows the watchlist to a short list worth trading."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from . import indicators as ind
from . import ta as TA
from .config import ETFS, RULES, WATCHLIST
from .liquidity import rel_volume


@dataclass
class Candidate:
    ticker: str
    sector: str
    price: float
    bias: str
    support: float | None
    resistance: float | None
    expiration: str | None
    dte: int | None
    atm_iv: float | None
    iv_rank: float | None
    iv_rank_source: str  # "IV" once 30+ days of snapshots exist, else "HV proxy"
    expected_move: float | None
    earnings: str | None  # ISO date, "none" for ETFs, None when unknown
    structure: str | None  # bull_put, bear_call, iron_condor or None
    status: str  # ready, watch, blocked
    note: str
    chain: list = field(default_factory=list, repr=False)
    avg_volume: float = 0.0
    rel_volume: float | None = None
    ta: dict = field(default_factory=dict, repr=False)

    @property
    def em_pct(self) -> float | None:
        return None if not self.expected_move else round(100 * self.expected_move / self.price, 1)


def pick_expiration(expirations: list[str], today: dt.date | None = None) -> tuple[str | None, int | None]:
    today = today or dt.date.today()
    best, best_gap = None, None
    for e in expirations:
        dte = (dt.date.fromisoformat(e) - today).days
        if RULES.min_dte <= dte <= RULES.max_dte:
            gap = abs(dte - RULES.target_dte)
            if best_gap is None or gap < best_gap:
                best, best_gap = e, gap
    if best is None:
        return None, None
    return best, (dt.date.fromisoformat(best) - today).days


def atm_iv(chain: list, price: float) -> float | None:
    ivs = []
    for kind in ("put", "call"):
        legs = [o for o in chain if o.option_type == kind and o.iv]
        if legs:
            nearest = min(legs, key=lambda o: abs(o.strike - price))
            ivs.append(float(nearest.iv))
    return round(sum(ivs) / len(ivs), 4) if ivs else None


def choose_structure(bias: str, ivr: float | None) -> str | None:
    if bias == "bullish":
        return "bull_put"
    if bias == "bearish":
        return "bear_call"
    if bias == "neutral" and ivr is not None and ivr >= RULES.condor_min_iv_rank:
        return "iron_condor"
    return None


def scan_ticker(md, journal, ticker: str, today: dt.date | None = None, spy_bars: list | None = None) -> Candidate:
    """md is a Tradier client (or a test double with the same methods)."""
    today = today or dt.date.today()
    if spy_bars is None and ticker != "SPY":
        try:
            spy_bars = md.daily_history("SPY")
        except Exception:
            spy_bars = None
    sector = WATCHLIST.get(ticker, "other")
    bars = md.daily_history(ticker)
    if len(bars) < 60:
        return Candidate(ticker, sector, 0, "neutral", None, None, None, None, None, None, "-", None, None,
                         None, "blocked", "Not enough price history")
    price = float(bars[-1]["close"])
    support, resistance = ind.htf_levels(bars, price)

    avg_vol = ind.avg_volume(bars[:-1]) if len(bars) > 21 else ind.avg_volume(bars)
    rvol = rel_volume(bars)
    tech = TA.analyze(bars, spy_bars if ticker != "SPY" else None, rvol)
    bias = tech["bias"]

    def done(status, note, **kw):
        base = dict(ticker=ticker, sector=sector, price=price, bias=bias, support=support,
                    resistance=resistance, expiration=None, dte=None, atm_iv=None, iv_rank=None,
                    iv_rank_source="-", expected_move=None, earnings=None, structure=None,
                    status=status, note=note, avg_volume=avg_vol, rel_volume=rvol, ta=tech)
        base.update(kw)
        return Candidate(**base)

    if price < RULES.min_underlying_price:
        return done("blocked", f"Price under ${RULES.min_underlying_price:g}")
    if avg_vol < RULES.min_avg_volume:
        return done("blocked", f"Stock volume too thin ({avg_vol / 1e6:.1f}M a day)")

    exp, dte = pick_expiration(md.expirations(ticker), today)
    if not exp:
        return done("blocked", "No expiration 30 to 45 days out")
    chain = md.chain(ticker, exp)
    iv = atm_iv(chain, price)
    if iv:
        journal.record_iv(ticker, iv)
    hist = journal.iv_series(ticker)
    ivr = ind.iv_rank(hist[:-1], iv) if iv else None
    source = "IV"
    if ivr is None:
        ivr, source = ind.hv_rank(bars), "HV proxy"
    em = ind.expected_move(price, iv, dte) if iv else None

    if ticker in ETFS:
        earnings = "none"
    else:
        ed = md.next_earnings(ticker)
        earnings = ed.isoformat() if ed else None

    structure = choose_structure(bias, ivr)
    common = dict(expiration=exp, dte=dte, atm_iv=iv, iv_rank=ivr, iv_rank_source=source,
                  expected_move=em, earnings=earnings, structure=structure, chain=chain)

    if earnings not in ("none", None) and earnings <= exp:
        return done("blocked", "Earnings before expiration", **common)
    if earnings is None:
        return done("blocked", "Earnings date unknown", **common)
    if ivr is None or ivr < RULES.min_iv_rank:
        return done("watch", "IV too low to sell", **common)
    if structure is None:
        if bias == "mixed":
            return done("watch", f"Mixed technicals (bull {tech['bull']}, bear {tech['bear']}, "
                                 f"range {tech['range']}/{tech['range_max']})", **common)
        return done("watch", "Sideways but IV not high enough for a condor", **common)
    return done("ready", "Passed scanner filters", **common)


def scan(md, journal, tickers: list[str] | None = None, limit: int = 5) -> list[Candidate]:
    out = []
    try:
        spy = md.daily_history("SPY")
    except Exception:
        spy = None
    for t in tickers or list(WATCHLIST):
        try:
            out.append(scan_ticker(md, journal, t, spy_bars=spy))
        except Exception as e:  # one bad ticker never stops the run
            out.append(Candidate(t, WATCHLIST.get(t, "other"), 0, "neutral", None, None, None, None, None, None,
                                 "-", None, None, None, "blocked", f"Data error: {str(e)[:80]}"))
    order = {"ready": 0, "watch": 1, "blocked": 2}
    out.sort(key=lambda c: (order[c.status], -(c.iv_rank or 0)))
    return out[:limit] if limit else out
