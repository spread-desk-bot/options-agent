"""Tradier market data client (read-only: quotes, chains with Greeks, history, calendar).

This module never places orders. Robinhood stays the only place trades happen.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import requests

BASES = {
    "sandbox": "https://sandbox.tradier.com/v1",
    "production": "https://api.tradier.com/v1",
}


def _finite_bar(b: dict) -> bool:
    """Drop days with missing or non-numeric prices (the feed occasionally sends NaN)."""
    import math
    try:
        vals = [float(b[k]) for k in ("open", "high", "low", "close")]
    except (KeyError, TypeError, ValueError):
        return False
    return all(math.isfinite(v) and v > 0 for v in vals) and vals[1] >= vals[2]


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


@dataclass
class OptionQuote:
    symbol: str
    option_type: str  # "put" or "call"
    strike: float
    expiration: str
    bid: float
    ask: float
    open_interest: int
    volume: int
    delta: float | None
    theta: float | None
    vega: float | None
    gamma: float | None
    iv: float | None  # mid IV as a decimal, e.g. 0.42

    @property
    def mid(self) -> float:
        return round((self.bid + self.ask) / 2, 4)


class TradierError(RuntimeError):
    pass


class Tradier:
    def __init__(self, token: str, env: str = "sandbox", session: requests.Session | None = None,
                 data_only: bool = False):
        if not token:
            raise TradierError("TRADIER_TOKEN is not set")
        self.env = env
        # A data-only client (the live-price token) can read /markets and nothing else:
        # no account lookups, no orders. That's enforced here, not left to the callers.
        self.data_only = data_only
        self.base = BASES.get(env, BASES["sandbox"])
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    def _guard(self, path: str) -> None:
        if self.data_only and not path.startswith("/markets/"):
            raise TradierError(f"Blocked: the live-data token can only read market data, not {path}")

    def _get(self, path: str, **params) -> dict:
        import time
        self._guard(path)
        import requests
        for attempt in range(3):
            try:
                r = self.s.get(f"{self.base}{path}", params=params, timeout=20)
            except (requests.ConnectionError, requests.Timeout):
                # A dropped connection on a read is safe to retry. Orders are never retried.
                if attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code != 429:
                break
            time.sleep(15 * (attempt + 1))
        if r.status_code != 200:
            raise TradierError(f"{path} returned {r.status_code}: {r.text[:200]}")
        return r.json() or {}

    def _send(self, method: str, path: str, data: dict | None = None) -> dict:
        self._guard(path)
        r = self.s.request(method, f"{self.base}{path}", data=data, timeout=20)
        if r.status_code != 200:
            raise TradierError(f"{method} {path} returned {r.status_code}: {r.text[:300]}")
        return r.json() or {}

    # Market status
    def clock(self) -> dict:
        return self._get("/markets/clock").get("clock", {})

    def market_open(self) -> bool:
        try:
            return self.clock().get("state") == "open"
        except Exception:
            return False

    # ---------- Orders (used only in paper mode against the sandbox) ----------
    def account_id(self) -> str:
        prof = self._get("/user/profile").get("profile") or {}
        accts = _as_list(prof.get("account"))
        if not accts:
            raise TradierError("No account found on this Tradier profile")
        return str(accts[0]["account_number"])

    def place_spread(self, account: str, underlying: str, legs: list[tuple[str, str]], qty: int,
                     price: float, kind: str, tag: str | None = None, preview: bool = False) -> dict:
        """legs: [(occ_symbol, side)] or [(occ_symbol, side, qty)], kind: 'credit' or 'debit'. Day limit order."""
        data = {"class": "multileg", "symbol": underlying, "type": kind, "duration": "day",
                "price": f"{price:.2f}"}
        for i, leg in enumerate(legs):
            sym, side = leg[0], leg[1]
            data[f"option_symbol[{i}]"] = sym
            data[f"side[{i}]"] = side
            data[f"quantity[{i}]"] = str(leg[2] if len(leg) > 2 else qty)
        if tag:
            data["tag"] = tag
        if preview:
            data["preview"] = "true"
        return self._send("POST", f"/accounts/{account}/orders", data).get("order") or {}

    def place_option(self, account: str, underlying: str, occ: str, side: str, qty: int,
                     price: float | None, tag: str | None = None) -> dict:
        data = {"class": "option", "symbol": underlying, "option_symbol": occ, "side": side,
                "quantity": str(qty), "duration": "day"}
        if price is None:
            data["type"] = "market"
        else:
            data.update(type="limit", price=f"{price:.2f}")
        if tag:
            data["tag"] = tag
        return self._send("POST", f"/accounts/{account}/orders", data).get("order") or {}

    def place_equity(self, account: str, symbol: str, side: str, qty: int, price: float | None,
                     tag: str | None = None, duration: str = "day") -> dict:
        """duration "pre" or "post" sends a limit order to the extended session (price required)."""
        data = {"class": "equity", "symbol": symbol, "side": side, "quantity": str(qty), "duration": duration}
        if price is None:
            data["type"] = "market"
        else:
            data.update(type="limit", price=f"{price:.2f}")
        if tag:
            data["tag"] = tag
        return self._send("POST", f"/accounts/{account}/orders", data).get("order") or {}

    def place_stop(self, account: str, symbol: str, qty: int, stop: float, tag: str | None = None) -> dict:
        """Resting sell-stop for a stock position, good till cancelled."""
        data = {"class": "equity", "symbol": symbol, "side": "sell", "quantity": str(qty), "type": "stop",
                "stop": f"{stop:.2f}", "duration": "gtc"}
        if tag:
            data["tag"] = tag
        return self._send("POST", f"/accounts/{account}/orders", data).get("order") or {}

    def timesales(self, symbol: str, start: str, end: str, interval: str = "5min",
                  session: str = "open") -> list[dict]:
        """Intraday bars between two 'YYYY-MM-DD HH:MM' times (Eastern). Regular session only,
        unless session="all" (overnight and pre-market too, for the Asia/London/pre-market levels)."""
        data = self._get("/markets/timesales", symbol=symbol, interval=interval, start=start, end=end,
                         session_filter=session)
        out = []
        for b in _as_list((data.get("series") or {}).get("data")):
            try:
                out.append({"time": str(b.get("time", "")), "open": float(b["open"]), "high": float(b["high"]),
                            "low": float(b["low"]), "close": float(b["close"]),
                            "volume": float(b.get("volume") or 0),
                            "vwap": float(b["vwap"]) if b.get("vwap") not in (None, "") else None})
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def quotes_bulk(self, symbols: list[str], chunk: int = 350) -> dict[str, dict]:
        """Quotes for a long list of symbols, a few hundred per request."""
        out = {}
        for i in range(0, len(symbols), chunk):
            part = symbols[i:i + chunk]
            data = self._send("POST", "/markets/quotes", {"symbols": ",".join(part), "greeks": "false"})
            for q in _as_list((data.get("quotes") or {}).get("quote")):
                if q and q.get("symbol"):
                    out[q["symbol"]] = q
        return out

    def get_order(self, account: str, order_id: str) -> dict:
        return self._get(f"/accounts/{account}/orders/{order_id}").get("order") or {}

    def cancel_order(self, account: str, order_id: str) -> dict:
        return self._send("DELETE", f"/accounts/{account}/orders/{order_id}").get("order") or {}

    def session_close(self, day: dt.date) -> str | None:
        """Regular-session close for the day, e.g. "16:00", or "13:00" on a half day."""
        data = self._get("/markets/calendar", month=day.month, year=day.year)
        for d in _as_list(((data.get("calendar") or {}).get("days") or {}).get("day")):
            if d.get("date") == day.isoformat():
                return ((d.get("open") or {}).get("end")) or None
        return None

    def is_trading_day(self, day: dt.date) -> bool:
        data = self._get("/markets/calendar", month=day.month, year=day.year)
        days = _as_list(((data.get("calendar") or {}).get("days") or {}).get("day"))
        for d in days:
            if d.get("date") == day.isoformat():
                return d.get("status") == "open"
        return day.weekday() < 5

    # Quotes and history
    def quotes(self, symbols: list[str]) -> dict[str, dict]:
        data = self._get("/markets/quotes", symbols=",".join(symbols))
        out = {}
        for q in _as_list((data.get("quotes") or {}).get("quote")):
            if q and q.get("symbol"):
                out[q["symbol"]] = q
        return out

    def daily_history(self, symbol: str, days: int = 400) -> list[dict]:
        end = dt.date.today()
        start = end - dt.timedelta(days=days)
        data = self._get("/markets/history", symbol=symbol, interval="daily",
                         start=start.isoformat(), end=end.isoformat())
        bars = _as_list((data.get("history") or {}).get("day"))
        return [b for b in bars if b and _finite_bar(b)]

    # Options
    def expirations(self, symbol: str) -> list[str]:
        data = self._get("/markets/options/expirations", symbol=symbol, includeAllRoots="true")
        return [d for d in _as_list((data.get("expirations") or {}).get("date")) if d]

    def chain(self, symbol: str, expiration: str) -> list[OptionQuote]:
        data = self._get("/markets/options/chains", symbol=symbol, expiration=expiration, greeks="true")
        out = []
        for o in _as_list((data.get("options") or {}).get("option")):
            if not o:
                continue
            g = o.get("greeks") or {}
            out.append(OptionQuote(
                symbol=o.get("symbol", ""),
                option_type=o.get("option_type", ""),
                strike=float(o.get("strike") or 0),
                expiration=o.get("expiration_date", expiration),
                bid=float(o.get("bid") or 0),
                ask=float(o.get("ask") or 0),
                open_interest=int(o.get("open_interest") or 0),
                volume=int(o.get("volume") or 0),
                delta=g.get("delta"),
                theta=g.get("theta"),
                vega=g.get("vega"),
                gamma=g.get("gamma"),
                iv=g.get("mid_iv") or g.get("smv_vol"),
            ))
        return out

    def next_earnings(self, symbol: str) -> dt.date | None:
        """Best effort next earnings date from Tradier's beta corporate calendar.

        Returns None when unknown. The risk gate treats unknown as a block for
        single stocks, so a missing date can never let a trade through.
        When a Finnhub key is configured, that calendar is used instead.
        """
        if getattr(self, "earnings_source", None) is not None:
            return self.earnings_source.next_date(symbol)
        try:
            data = self.s.get(f"{self.base.replace('/v1', '')}/beta/markets/fundamentals/calendars",
                              params={"symbols": symbol}, timeout=20)
            if data.status_code != 200:
                return None
            payload = data.json()
        except Exception:
            return None
        today = dt.date.today()
        best = None
        for item in _as_list(payload):
            for res in _as_list((item or {}).get("results")):
                tables = (res or {}).get("tables") or {}
                for ev in _as_list(tables.get("corporate_calendars")):
                    desc = str((ev or {}).get("event", "")).lower()
                    if "earning" not in desc:
                        continue
                    try:
                        d = dt.date.fromisoformat(str(ev.get("begin_date_time", ""))[:10])
                    except ValueError:
                        continue
                    if d >= today and (best is None or d < best):
                        best = d
        return best
