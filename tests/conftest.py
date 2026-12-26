import pytest


@pytest.fixture(autouse=True)
def _market_hours(monkeypatch):
    """Paper tests place and fill orders 'now'; keep them from expiring when the suite runs after 3:59 PM ET."""
    from agent import paper
    monkeypatch.setattr(paper, "_after_close", lambda now: False)
