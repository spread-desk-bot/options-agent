"""Earnings dates from Finnhub's free earnings calendar.

One call per run fetches every US earnings date for the next 70 days. A ticker that
does not appear in that window has no earnings before any 30 to 45 day expiration,
so it is reported as "after the window". If the call fails, dates stay unknown and
the risk gate keeps blocking single stocks, so a data outage can never let a trade
through an earnings report.
"""
from __future__ import annotations

import datetime as dt

import requests

URL = "https://finnhub.io/api/v1/calendar/earnings"
WINDOW_DAYS = 70


class Earnings:
    def __init__(self, key: str, session: requests.Session | None = None):
        self.key = key
        self.s = session or requests.Session()
        self._dates: dict[str, dt.date] | None = None
        self._ok = False
        self.today = dt.date.today()

    def _load(self) -> None:
        if self._dates is not None:
            return
        self._dates = {}
        try:
            r = self.s.get(URL, params={"from": self.today.isoformat(),
                                        "to": (self.today + dt.timedelta(days=WINDOW_DAYS)).isoformat()},
                           headers={"X-Finnhub-Token": self.key}, timeout=30)
            r.raise_for_status()
            for item in (r.json() or {}).get("earningsCalendar") or []:
                sym, d = item.get("symbol"), item.get("date")
                if not sym or not d:
                    continue
                try:
                    day = dt.date.fromisoformat(d[:10])
                except ValueError:
                    continue
                if day >= self.today and (sym not in self._dates or day < self._dates[sym]):
                    self._dates[sym] = day
            self._ok = True
        except Exception as e:
            print(f"[earnings] Finnhub calendar unavailable: {e}")
            self._ok = False

    def next_date(self, symbol: str) -> dt.date | None:
        """Next earnings date, a date past the window if none is scheduled, or None if unknown."""
        self._load()
        if not self._ok:
            return None
        return self._dates.get(symbol, self.today + dt.timedelta(days=WINDOW_DAYS + 1))
