import datetime as dt

from agent.earnings import WINDOW_DAYS, Earnings


class Resp:
    def __init__(self, data, code=200):
        self.data, self.status_code = data, code

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError("bad")

    def json(self):
        return self.data


class Sess:
    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def get(self, *a, **k):
        self.calls += 1
        return self.resp


def test_dates_and_window():
    today = dt.date.today()
    soon = (today + dt.timedelta(days=20)).isoformat()
    later = (today + dt.timedelta(days=50)).isoformat()
    s = Sess(Resp({"earningsCalendar": [{"symbol": "NVDA", "date": later}, {"symbol": "NVDA", "date": soon},
                                        {"symbol": "AMD", "date": later}]}))
    e = Earnings("k", s)
    assert e.next_date("NVDA").isoformat() == soon  # earliest wins
    assert e.next_date("AMD").isoformat() == later
    assert e.next_date("PLTR") == today + dt.timedelta(days=WINDOW_DAYS + 1)  # none scheduled in window
    assert s.calls == 1  # one call per run


def test_failure_means_unknown():
    e = Earnings("k", Sess(Resp({}, code=401)))
    assert e.next_date("NVDA") is None
