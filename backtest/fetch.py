"""Download price history from Tradier for the backtests (runs in GitHub Actions, where the
live-data token is). Read-only market data calls only.

The bundle is encrypted with backtest/bt_pub.pem before it leaves the runner (the repo is
public and the data is licensed to the account holder), and pushed to the bt-data branch.
A manifest with counts and coverage, but no prices, is pushed next to it.

What it gets:
  - Daily bars: SPY, QQQ, IWM, DIA, VIX since 2005; the option watchlist for 3 years.
  - Intraday bars for SPY and QQQ at 1, 5 and 15 minutes, as far back as Tradier serves them.
  - 5-minute bars for SPY and QQQ same-day options (strikes across each day's range), if
    Tradier still serves expired contracts.
  - Momentum: daily bars for every listed stock that trades near $1 to $10, then 5-minute bars
    for each day's gappers and the previous day's strong closers.
"""
from __future__ import annotations

import base64
import datetime as dt
import gzip
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.tradier import Tradier, _as_list  # noqa: E402
from agent.config import WATCHLIST  # noqa: E402

RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "65"))   # leaves room for the live bot on the same token (Tradier allows 120 a minute)
_last = [0.0]
CALLS = {"n": 0, "errors": 0}
ERRORS: list[str] = []


def throttle():
    gap = 60.0 / RATE_PER_MIN
    wait = _last[0] + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()


def get(T, path, **params):
    throttle()
    CALLS["n"] += 1
    try:
        return T._get(path, **params)
    except Exception as e:  # keep going, record it
        CALLS["errors"] += 1
        if len(ERRORS) < 40:
            ERRORS.append(f"{path} {params.get('symbol', '')}: {str(e)[:150]}")
        return {}


def history(T, sym, start, end=None, interval="daily"):
    d = get(T, "/markets/history", symbol=sym, interval=interval, start=start,
            end=end or dt.date.today().isoformat())
    out = []
    for b in _as_list((d.get("history") or {}).get("day")):
        try:
            out.append([b["date"], float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]),
                        float(b.get("volume") or 0)])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def timesales(T, sym, start, end, interval, session="open"):
    d = get(T, "/markets/timesales", symbol=sym, interval=interval, start=start, end=end,
            session_filter=session)
    out = []
    for b in _as_list((d.get("series") or {}).get("data")):
        try:
            out.append([str(b["time"]), float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]),
                        float(b.get("volume") or 0)])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def occ(root, day: str, kind: str, strike: float) -> str:
    y, m, d = day.split("-")
    return f"{root}{y[2:]}{m}{d}{kind}{int(round(strike * 1000)):08d}"


ETFS = ["IWM", "DIA", "XLK", "XLF", "XLE"]


def intraday_for(T, syms, days, man, data):
    for s in syms:
        data["intraday"][s] = {}
        for iv in ["1min", "5min", "15min"]:
            got = {}
            for day in reversed(days):
                bars = timesales(T, s, f"{day} 09:30", f"{day} 16:00", iv)
                if bars:
                    got[day] = bars
                elif len(got) > 3:
                    break
            data["intraday"][s][iv] = got
        man["steps"][f"intraday_{s}"] = {iv: sorted(v)[:1] + [len(v)] for iv, v in data["intraday"][s].items()}


def options_for(T, syms, data, man):
    for s in syms:
        five = data["intraday"][s]["5min"]
        data["options"][s] = {}
        served = 0
        for i, day in enumerate(sorted(five, reverse=True)):
            bars = five[day]
            lo = min(b[3] for b in bars)
            hi = max(b[2] for b in bars)
            got = {}
            for k in range(int(lo) - 1, int(hi) + 3):
                for kind in "CP":
                    b = timesales(T, occ(s, day, kind, k), f"{day} 09:30", f"{day} 16:00", "5min")
                    if b:
                        got[f"{kind}{k}"] = b
            if got:
                served += 1
                data["options"][s][day] = got
            if i >= 2 and served == 0:
                break
        man["steps"][f"options_{s}"] = {"days": len(data["options"][s])}


def main_etf():
    t0 = time.time()
    T = Tradier(os.environ["TRADIER_DATA_TOKEN"], env="production", data_only=True)
    today = dt.date.today()
    data = {"meta": {"made": dt.datetime.utcnow().isoformat(timespec="seconds")},
            "daily": {}, "intraday": {}, "options": {}}
    man = {"steps": {}}
    for s in ETFS:
        data["daily"][s] = history(T, s, "2005-01-01")
    days = [d[0] for d in data["daily"]["IWM"] if d[0] >= (today - dt.timedelta(days=95)).isoformat()]
    intraday_for(T, ETFS, days, man, data)
    options_for(T, ["IWM"], data, man)
    finish(data, man, t0)


def main_stocks():
    """5- and 15-minute bars for the scanner's stocks, one request per ticker and interval."""
    t0 = time.time()
    T = Tradier(os.environ["TRADIER_DATA_TOKEN"], env="production", data_only=True)
    today = dt.date.today()
    data = {"meta": {"made": dt.datetime.utcnow().isoformat(timespec="seconds")},
            "daily": {}, "intraday": {}, "options": {}}
    man = {"steps": {}}
    syms = [s for s in WATCHLIST if s not in ("SPY", "QQQ", "IWM", "DIA", "XLF", "XLE", "XLK")]
    for s in syms:
        data["daily"][s] = history(T, s, "2018-01-01")
        data["intraday"][s] = {}
        for iv, back in (("5min", 56), ("15min", 56)):
            bars = timesales(T, s, f"{(today - dt.timedelta(days=back)).isoformat()} 09:30",
                             f"{today.isoformat()} 16:00", iv)
            by = {}
            for b in bars:
                by.setdefault(b[0][:10], []).append(b)
            data["intraday"][s][iv] = by
        man["steps"][s] = {iv: len(v) for iv, v in data["intraday"][s].items()}
    finish(data, man, t0)


LEV = ["TQQQ", "SQQQ", "SOXL", "SOXS", "UPRO", "SPXU"]


def main_inplay():
    """Stocks in play: first-5-minute relative volume across every liquid stock. The runner keeps
    full 5-minute bars only for the top names each day (plus the leveraged ETFs)."""
    t0 = time.time()
    T = Tradier(os.environ["TRADIER_DATA_TOKEN"], env="production", data_only=True)
    today = dt.date.today()
    data = {"meta": {"made": dt.datetime.utcnow().isoformat(timespec="seconds")},
            "daily": {}, "intraday": {}, "options": {}, "inplay": {}, "inplay_rank": {}}
    man = {"steps": {}}
    start = f"{(today - dt.timedelta(days=56)).isoformat()} 09:30"
    end = f"{today.isoformat()} 16:00"
    for s in LEV:
        data["daily"][s] = history(T, s, "2018-01-01")
        data["intraday"][s] = {}
        for iv in ("5min", "15min"):
            by = {}
            for b in timesales(T, s, start, end, iv):
                by.setdefault(b[0][:10], []).append(b)
            data["intraday"][s][iv] = by
    syms = []
    try:
        c = sqlite3.connect("data/agent.db")
        row = c.execute("select value from kv where key='universe'").fetchone()
        syms = json.loads(row[0])["symbols"] if row else []
    except Exception as e:
        ERRORS.append(f"universe: {e}")
    quotes = {}
    for i in range(0, len(syms), 350):
        throttle()
        CALLS["n"] += 1
        try:
            quotes.update(T.quotes_bulk(syms[i:i + 350], chunk=350))
        except Exception as e:
            ERRORS.append(f"quotes: {str(e)[:150]}")
    keep = []
    for s, q in quotes.items():
        try:
            last, avg = float(q.get("last") or 0), float(q.get("average_volume") or 0)
        except (TypeError, ValueError):
            continue
        if last >= 5 and avg >= 800_000:
            keep.append(s)
    man["steps"]["universe"] = {"listed": len(syms), "quoted": len(quotes), "liquid": len(keep)}
    # Per stock and day: first 5-minute bar, the day's range and volume. Full bars kept aside.
    feats: dict[str, dict[str, list]] = {}
    full: dict[str, dict[str, list]] = {}
    for s in keep:
        by = {}
        for b in timesales(T, s, start, end, "5min"):
            by.setdefault(b[0][:10], []).append(b)
        if not by:
            continue
        full[s] = by
        f = {}
        for d, bars in by.items():
            if not bars or bars[0][0][11:16] != "09:30":
                continue
            f[d] = [bars[0][1], bars[0][4], bars[0][5], max(b[2] for b in bars) - min(b[3] for b in bars),
                    sum(b[5] for b in bars), bars[-1][4]]
        feats[s] = f
    days = sorted({d for f in feats.values() for d in f})
    for i, d in enumerate(days):
        if i < 14:
            continue
        prior = days[i - 14:i]
        rows = []
        for s, f in feats.items():
            if d not in f or any(p not in f for p in prior):
                continue
            v0 = sum(f[p][2] for p in prior) / 14
            atr = sum(f[p][3] for p in prior) / 14
            dv = sum(f[p][4] for p in prior) / 14
            o = f[d][0]
            if v0 <= 0 or o < 5 or dv < 1_000_000 or atr < 0.5:
                continue
            rows.append((f[d][2] / v0, s, round(atr, 4)))
        rows.sort(reverse=True)
        data["inplay_rank"][d] = [[s, round(rv, 2), atr] for rv, s, atr in rows[:40]]
        for rv, s, atr in rows[:40]:
            data["inplay"][f"{s}|{d}"] = full[s][d]
    man["steps"]["inplay"] = {"days": len(data["inplay_rank"]), "symbol_days": len(data["inplay"]),
                              "stocks_with_bars": len(full)}
    finish(data, man, t0)


def main_ext():
    """SPY and QQQ 5-minute bars including pre-market and after-hours, for session highs and lows."""
    t0 = time.time()
    T = Tradier(os.environ["TRADIER_DATA_TOKEN"], env="production", data_only=True)
    today = dt.date.today()
    data = {"meta": {"made": dt.datetime.utcnow().isoformat(timespec="seconds")},
            "daily": {}, "intraday": {}, "options": {}, "ext": {}}
    man = {"steps": {}}
    data["daily"]["VIX"] = history(T, "VIX", "2025-01-01")
    for s in ("SPY", "QQQ"):
        data["daily"][s] = history(T, s, "2025-01-01")
        data["intraday"][s] = {}
        for iv, sess, back in (("5min", "open", 56), ("15min", "open", 56), ("1min", "open", 27)):
            by = {}
            for b in timesales(T, s, f"{(today - dt.timedelta(days=back)).isoformat()} 09:30", f"{today} 16:00", iv, sess):
                by.setdefault(b[0][:10], []).append(b)
            data["intraday"][s][iv] = by
        by = {}
        for b in timesales(T, s, f"{(today - dt.timedelta(days=56)).isoformat()} 00:00", f"{today} 20:00", "5min", "all"):
            by.setdefault(b[0][:10], []).append(b)
        data["ext"][s] = by
        man["steps"][s] = {"ext_days": len(by), "first": min(by) if by else None,
                           "bars_per_day": round(sum(len(v) for v in by.values()) / max(1, len(by)))}
    finish(data, man, t0)


def finish(data, man, t0):
    man["calls"] = CALLS
    man["errors"] = ERRORS
    man["minutes"] = round((time.time() - t0) / 60, 1)
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    raw = gzip.compress(json.dumps(data, separators=(",", ":")).encode())
    key = Fernet.generate_key()
    pub = serialization.load_pem_public_key(Path("backtest/bt_pub.pem").read_bytes())
    wrapped = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    out = Path("bt-out")
    out.mkdir(exist_ok=True)
    (out / "bundle.key").write_bytes(base64.b64encode(wrapped))
    (out / "bundle.enc").write_bytes(Fernet(key).encrypt(raw))
    man["bundle_mb"] = round(len(raw) / 1e6, 2)
    (out / "manifest.json").write_text(json.dumps(man, indent=1))
    print(json.dumps(man, indent=1)[:4000])


def main():
    t0 = time.time()
    T = Tradier(os.environ["TRADIER_DATA_TOKEN"], env="production", data_only=True)
    today = dt.date.today()
    data = {"meta": {"made": dt.datetime.utcnow().isoformat(timespec="seconds")},
            "daily": {}, "intraday": {}, "options": {}, "mom_bars": {}, "mom_daily": {}}
    man = {"steps": {}}

    # 1. Long daily history.
    for s in ["SPY", "QQQ", "IWM", "DIA", "VIX"]:
        data["daily"][s] = history(T, s, "2005-01-01")
    for s in WATCHLIST:
        if s not in data["daily"]:
            data["daily"][s] = history(T, s, (today - dt.timedelta(days=3 * 365)).isoformat())
    man["steps"]["daily"] = {k: [len(v), v[0][0] if v else None] for k, v in data["daily"].items()}

    # 2. SPY / QQQ intraday at each timeframe, as far back as served (one request per day keeps
    #    responses small and shows exactly which days exist).
    days = [d[0] for d in data["daily"]["SPY"] if d[0] >= (today - dt.timedelta(days=95)).isoformat()]
    for s in ["SPY", "QQQ"]:
        data["intraday"][s] = {}
        for iv in ["1min", "5min", "15min"]:
            got = {}
            for day in reversed(days):
                bars = timesales(T, s, f"{day} 09:30", f"{day} 16:00", iv)
                if bars:
                    got[day] = bars
                elif len(got) > 3:
                    break   # older days not served at this interval
            data["intraday"][s][iv] = got
        man["steps"][f"intraday_{s}"] = {iv: sorted(v)[:1] + [len(v)] for iv, v in data["intraday"][s].items()}

    # 3. Same-day options on SPY / QQQ, 5-minute bars, for strikes across each day's range.
    for s in ["SPY", "QQQ"]:
        five = data["intraday"][s]["5min"]
        data["options"][s] = {}
        served = 0
        for i, day in enumerate(sorted(five, reverse=True)):
            bars = five[day]
            lo = min(b[3] for b in bars)
            hi = max(b[2] for b in bars)
            strikes = range(int(lo) - 1, int(hi) + 3)
            got = {}
            for k in strikes:
                for kind in "CP":
                    sym = occ(s, day, kind, k)
                    b = timesales(T, sym, f"{day} 09:30", f"{day} 16:00", "5min")
                    if b:
                        got[f"{kind}{k}"] = b
            if got:
                served += 1
                data["options"][s][day] = got
            if i >= 2 and served == 0:
                break   # expired contracts aren't served
        man["steps"][f"options_{s}"] = {"days": len(data["options"][s])}

    # 4. Momentum universe: listed common stocks, trading near $1 to $10 now.
    syms = []
    try:
        c = sqlite3.connect("data/agent.db")
        row = c.execute("select value from kv where key='universe'").fetchone()
        syms = json.loads(row[0])["symbols"] if row else []
    except Exception as e:
        ERRORS.append(f"universe: {e}")
    quotes = {}
    for i in range(0, len(syms), 350):
        throttle()
        CALLS["n"] += 1
        try:
            part = T.quotes_bulk(syms[i:i + 350], chunk=350)
            quotes.update(part)
        except Exception as e:
            ERRORS.append(f"quotes: {str(e)[:150]}")
    keep = []
    for s, q in quotes.items():
        try:
            last, avg = float(q.get("last") or 0), float(q.get("average_volume") or 0)
        except (TypeError, ValueError):
            continue
        if 0.5 <= last <= 25 and avg * last >= 200_000:
            keep.append(s)
    man["steps"]["universe"] = {"listed": len(syms), "quoted": len(quotes), "kept": len(keep)}
    start = (today - dt.timedelta(days=150)).isoformat()
    for s in keep:
        h = history(T, s, start)
        if h:
            data["mom_daily"][s] = h
    man["steps"]["mom_daily"] = len(data["mom_daily"])

    # 5. Candidate days: gappers (open 4%+ over yesterday's close, $1 to $10) and yesterday's
    #    strong closers. 5-minute bars for each, on every day the 5-minute SPY data covers.
    five_days = set(data["intraday"]["SPY"]["5min"])
    want: dict[str, set] = {}
    for s, h in data["mom_daily"].items():
        for j in range(21, len(h)):
            d, o, hi, lo, c, v = h[j]
            pc = h[j - 1][4]
            if d not in five_days or pc <= 0:
                continue
            avg_dv = sum(x[4] * x[5] for x in h[j - 20:j]) / 20
            gap = o / pc - 1
            if 1 <= o <= 10 and gap >= 0.04 and avg_dv >= 300_000:
                want.setdefault(d, set()).add((s, gap, "gap"))
            # strong close on day j-1 -> watch on day j
            pd, po, ph, pl, pcl, pv = h[j - 1]
            ppc = h[j - 2][4]
            avg_v = sum(x[5] for x in h[j - 21:j - 1]) / 20
            if (1 <= pcl <= 5 and ppc > 0 and 5 <= 100 * (pcl / ppc - 1) <= 40 and avg_v and pv / avg_v >= 3
                    and pcl * pv >= 5_000_000 and ph > pl and (pcl - pl) / (ph - pl) >= 0.6):
                want.setdefault(d, set()).add((s, 0.0, "closer"))
    n_req = 0
    for d in sorted(want, reverse=True):
        rows = sorted(want[d], key=lambda r: (r[2] != "closer", -r[1]))[:45]
        for s, gap, src in rows:
            b = timesales(T, s, f"{d} 09:30", f"{d} 16:00", "5min")
            n_req += 1
            if b:
                data["mom_bars"][f"{s}|{d}"] = {"src": src, "bars": b}
    man["steps"]["mom_bars"] = {"days": len(want), "requested": n_req, "got": len(data["mom_bars"])}

    man["calls"] = CALLS
    man["errors"] = ERRORS
    man["minutes"] = round((time.time() - t0) / 60, 1)

    # Encrypt and write.
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    raw = gzip.compress(json.dumps(data, separators=(",", ":")).encode())
    key = Fernet.generate_key()
    pub = serialization.load_pem_public_key(Path("backtest/bt_pub.pem").read_bytes())
    wrapped = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    out = Path("bt-out")
    out.mkdir(exist_ok=True)
    (out / "bundle.key").write_bytes(base64.b64encode(wrapped))
    (out / "bundle.enc").write_bytes(Fernet(key).encrypt(raw))
    man["bundle_mb"] = round(len(raw) / 1e6, 2)
    (out / "manifest.json").write_text(json.dumps(man, indent=1))
    print(json.dumps(man, indent=1)[:4000])


if __name__ == "__main__":
    mode = os.environ.get("MODE")
    {"etf": main_etf, "stocks": main_stocks, "inplay": main_inplay, "ext": main_ext}.get(mode, main)()
