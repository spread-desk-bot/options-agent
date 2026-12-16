"""Technical analysis agent: scores a daily chart bullish, bearish or range-bound.

Pure functions over daily bars (dicts with open/high/low/close/volume), oldest first.
Every factor is listed with what it saw, so a ticket can show the full checklist.
"""
from __future__ import annotations

from statistics import mean, pstdev

# Confluence needed, per use
BIAS_MIN = 5            # points to call a chart bullish or bearish
BIAS_EDGE = 3           # and this many more than the other side
RANGE_MIN = 4           # of 5 range checks to call it sideways
BUY_PREMIUM_MIN = 6     # debit spreads and calls/puts need stronger confluence
SELL_PREMIUM_MIN = 5    # credit spreads
MIN_TREND_ADX = 18      # below this, a chart is not trending enough for a direction call


def _c(bars, k="close"):
    return [float(b[k]) for b in bars]


def sma(x, n):
    return mean(x[-n:]) if len(x) >= n else None


def ema_series(x, n):
    if len(x) < n:
        return []
    k = 2 / (n + 1)
    out = [mean(x[:n])]
    for v in x[n:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(x, n=14):
    if len(x) < n + 1:
        return None
    gains, losses = [], []
    for a, b in zip(x[:-1], x[1:]):
        d = b - a
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag, al = mean(gains[:n]), mean(losses[:n])
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return round(100 - 100 / (1 + ag / al), 1)


def macd_hist(x):
    """Last two MACD histogram values (12, 26, 9)."""
    e12, e26 = ema_series(x, 12), ema_series(x, 26)
    if not e26:
        return None
    line = [a - b for a, b in zip(e12[-len(e26):], e26)]
    sig = ema_series(line, 9)
    if len(sig) < 2:
        return None
    hist = [a - b for a, b in zip(line[-len(sig):], sig)]
    return hist[-2], hist[-1]


def true_ranges(bars):
    out = []
    for prev, b in zip(bars[:-1], bars[1:]):
        h, lo, pc = float(b["high"]), float(b["low"]), float(prev["close"])
        out.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return out


def atr(bars, n=14):
    tr = true_ranges(bars)
    if len(tr) < n:
        return None
    a = mean(tr[:n])
    for t in tr[n:]:
        a = (a * (n - 1) + t) / n
    return a


def adx(bars, n=14):
    if len(bars) < 2 * n + 1:
        return None
    pdm, ndm = [], []
    for prev, b in zip(bars[:-1], bars[1:]):
        up = float(b["high"]) - float(prev["high"])
        dn = float(prev["low"]) - float(b["low"])
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
    tr = true_ranges(bars)

    def wilder(x):
        s = sum(x[:n])
        out = [s]
        for v in x[n:]:
            s = s - s / n + v
            out.append(s)
        return out

    trs, ps, ns = wilder(tr), wilder(pdm), wilder(ndm)
    dx = []
    for t, p, m in zip(trs, ps, ns):
        if t == 0:
            dx.append(0.0)
            continue
        pdi, ndi = 100 * p / t, 100 * m / t
        dx.append(0.0 if pdi + ndi == 0 else 100 * abs(pdi - ndi) / (pdi + ndi))
    if len(dx) < n:
        return None
    a = mean(dx[:n])
    for d in dx[n:]:
        a = (a * (n - 1) + d) / n
    return round(a, 1)


def bb_width_pct(x, n=20, look=120):
    """Where today's Bollinger Band width sits in its own recent range, 0 to 100."""
    if len(x) < n + 20:
        return None
    widths = []
    for i in range(max(n, len(x) - look), len(x) + 1):
        w = x[i - n:i]
        m = mean(w)
        widths.append(4 * pstdev(w) / m if m else 0)
    lo, hi = min(widths), max(widths)
    return round(100 * (widths[-1] - lo) / (hi - lo), 0) if hi > lo else 50.0


def swings(bars, side=3):
    highs, lows = [], []
    for i in range(side, len(bars) - side):
        w = bars[i - side:i + side + 1]
        h, lo = float(bars[i]["high"]), float(bars[i]["low"])
        if h == max(float(b["high"]) for b in w):
            highs.append(h)
        if lo == min(float(b["low"]) for b in w):
            lows.append(lo)
    return highs, lows


def candle(bars) -> str | None:
    if len(bars) < 2:
        return None
    p, b = bars[-2], bars[-1]
    o, c, h, lo = (float(b[k]) for k in ("open", "close", "high", "low"))
    po, pc = float(p["open"]), float(p["close"])
    body, rng = abs(c - o), max(h - lo, 1e-9)
    if c > o and pc < po and c >= po and o <= pc:
        return "bullish engulfing"
    if c < o and pc > po and c <= po and o >= pc:
        return "bearish engulfing"
    lower, upper = min(o, c) - lo, h - max(o, c)
    if body / rng < 0.35 and lower >= 2 * body and upper <= body:
        return "hammer"
    if body / rng < 0.35 and upper >= 2 * body and lower <= body:
        return "shooting star"
    return None


def sweep(bars, look=20) -> str | None:
    """Liquidity sweep: the last bar ran a prior swing low/high and closed back inside."""
    if len(bars) < look + 2:
        return None
    prior = bars[-look - 1:-1]
    lo_prev = min(float(b["low"]) for b in prior)
    hi_prev = max(float(b["high"]) for b in prior)
    b = bars[-1]
    if float(b["low"]) < lo_prev and float(b["close"]) > lo_prev:
        return "bullish"
    if float(b["high"]) > hi_prev and float(b["close"]) < hi_prev:
        return "bearish"
    return None


def analyze(bars: list[dict], spy_bars: list[dict] | None = None, rel_volume: float | None = None) -> dict:
    """Return values, a factor checklist and bull/bear/range scores."""
    import math
    bars = [b for b in bars if all(math.isfinite(float(b.get(k) or "nan")) for k in ("open", "high", "low", "close"))]
    if spy_bars:
        spy_bars = [b for b in spy_bars if math.isfinite(float(b.get("close") or "nan"))]
    x = _c(bars)
    price = x[-1]
    s20, s50, s200 = sma(x, 20), sma(x, 50), sma(x, 200)
    r = rsi(x)
    mh = macd_hist(x)
    a = atr(bars)
    dx = adx(bars)
    bbw = bb_width_pct(x)
    hs, ls = swings(bars[-90:])
    cdl = candle(bars)
    sw = sweep(bars)
    rs = None
    if spy_bars and len(spy_bars) >= 21 and len(x) >= 21:
        sx = _c(spy_bars)
        rs = round(100 * ((x[-1] / x[-21]) - (sx[-1] / sx[-21])), 1)

    f = []  # (name, saw, bull points, bear points)

    def add(name, saw, bull=0, bear=0):
        f.append({"factor": name, "saw": saw, "bull": bull, "bear": bear})

    if s20 and s50:
        up, dn = price > s20 > s50, price < s20 < s50
        add("Trend (20/50-day)", f"price {price:.2f}, 20d {s20:.2f}, 50d {s50:.2f}", int(up), int(dn))
    if s200:
        add("Long-term (200-day)", f"{'above' if price > s200 else 'below'} {s200:.2f}", int(price > s200), int(price < s200))
    if r is not None:
        add("RSI", f"{r:.0f}", int(50 <= r <= 70), int(30 <= r <= 50))
        if r > 75:
            add("RSI overbought", f"{r:.0f}", -1, 0)
        if r < 25:
            add("RSI oversold", f"{r:.0f}", 0, -1)
    if mh:
        prev, now = mh
        add("MACD histogram", f"{now:+.3f} ({'rising' if now > prev else 'falling'})",
            int(now > 0 and now > prev), int(now < 0 and now < prev))
    if len(hs) >= 2 and len(ls) >= 2:
        hh, hl = hs[-1] > hs[-2], ls[-1] > ls[-2]
        lh, ll = hs[-1] < hs[-2], ls[-1] < ls[-2]
        saw = ("higher highs and higher lows" if hh and hl else "lower highs and lower lows" if lh and ll
               else "mixed swings")
        add("Market structure", saw, int(hh and hl), int(lh and ll))
    if rs is not None:
        add("Relative strength vs SPY", f"{rs:+.1f}% over 20 days", int(rs > 2), int(rs < -2))
    if rel_volume is not None and len(x) >= 2:
        upday = x[-1] > x[-2]
        conf = rel_volume >= 1.2
        add("Volume confirmation", f"{'up' if upday else 'down'} day on {rel_volume:.1f}x volume",
            int(conf and upday), int(conf and not upday))
    if cdl:
        add("Candle", cdl, int(cdl in ("bullish engulfing", "hammer")), int(cdl in ("bearish engulfing", "shooting star")))
    if sw:
        add("Liquidity sweep", f"{sw} sweep of the 20-day {'low' if sw == 'bullish' else 'high'}",
            int(sw == "bullish"), int(sw == "bearish"))
    if a and s20:
        ext = (price - s20) / a
        if ext > 2:
            add("Extension", f"{ext:.1f} ATR above the 20-day", -1, 0)
        elif ext < -2:
            add("Extension", f"{-ext:.1f} ATR below the 20-day", 0, -1)

    bull = sum(z["bull"] for z in f)
    bear = sum(z["bear"] for z in f)

    rng = []
    if dx is not None:
        rng.append(("ADX under 20 (no strong trend)", f"{dx:.0f}", dx < 20))
    if r is not None:
        rng.append(("RSI 40 to 60", f"{r:.0f}", 40 <= r <= 60))
    if bbw is not None:
        rng.append(("Bollinger Bands tight", f"width at {bbw:.0f}% of its range", bbw < 40))
    if a and s20:
        rng.append(("Price near the 20-day", f"{abs(price - s20) / a:.1f} ATR away", abs(price - s20) <= a))
    if len(hs) >= 2 and len(ls) >= 2:
        rng.append(("No trending structure", "mixed swings" if not ((hs[-1] > hs[-2] and ls[-1] > ls[-2]) or
                                                                   (hs[-1] < hs[-2] and ls[-1] < ls[-2])) else "trending",
                    not ((hs[-1] > hs[-2] and ls[-1] > ls[-2]) or (hs[-1] < hs[-2] and ls[-1] < ls[-2]))))
    range_score = sum(1 for _, _, ok in rng if ok)

    trending = dx is None or dx >= MIN_TREND_ADX  # a direction call needs some trend strength
    if trending and bull >= BIAS_MIN and bull - bear >= BIAS_EDGE:
        bias = "bullish"
    elif trending and bear >= BIAS_MIN and bear - bull >= BIAS_EDGE:
        bias = "bearish"
    elif range_score >= RANGE_MIN:
        bias = "neutral"
    else:
        bias = "mixed"

    return {
        "bias": bias, "bull": bull, "bear": bear, "range": range_score, "range_max": len(rng),
        "factors": f, "range_checks": [{"check": n, "saw": s, "ok": ok} for n, s, ok in rng],
        "rsi": r, "adx": dx, "atr": round(a, 4) if a else None, "rs_vs_spy": rs, "candle": cdl, "sweep": sw,
        "sma20": s20, "sma50": s50, "sma200": s200, "bb_width_pct": bbw,
    }


def score_for(ta: dict, direction: str) -> int:
    return ta["bull"] if direction == "bullish" else ta["bear"] if direction == "bearish" else ta["range"]


def summary(ta: dict, direction: str) -> str:
    """One line for a ticket: score plus the factors that counted."""
    if direction == "neutral":
        hits = [c["check"] for c in ta["range_checks"] if c["ok"]]
        return f"Range {ta['range']}/{ta['range_max']}: " + ", ".join(hits)
    key = "bull" if direction == "bullish" else "bear"
    hits = [f"{z['factor']} ({z['saw']})" for z in ta["factors"] if z[key] > 0]
    against = [z["factor"] for z in ta["factors"] if z[key] < 0]
    s = f"{'Bullish' if key == 'bull' else 'Bearish'} {ta[key]} pts: " + "; ".join(hits)
    return s + (f". Against: {', '.join(against)}" if against else "")
