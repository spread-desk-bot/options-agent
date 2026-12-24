"""Early closes. On a half day (the market closes at 1:00 PM instead of 4:00), every time the bot
keys off the close moves up by the same amount: the 3:30 PM same-day exit becomes 12:30, the
3:00 PM last SPY entry becomes 12:00, the 3:30 PM swing check becomes 12:30, and so on."""
from __future__ import annotations

SHIFT_MIN = 0          # minutes to move end-of-day times (negative on an early close)
CLOSE = (16, 0)


def set_close(hm: str | None) -> None:
    global SHIFT_MIN, CLOSE
    try:
        h, m = (int(x) for x in str(hm).split(":")[:2])
    except (TypeError, ValueError):
        h, m = 16, 0
    CLOSE = (h, m)
    SHIFT_MIN = (h * 60 + m) - 16 * 60


def at(h: int, m: int) -> tuple[int, int]:
    """An end-of-day time on a normal day, moved for today's close."""
    t = h * 60 + m + SHIFT_MIN
    return (t // 60, t % 60)


def label(h: int, m: int) -> str:
    hh, mm = at(h, m)
    return f"{(hh - 1) % 12 + 1}:{mm:02d} {'AM' if hh < 12 else 'PM'}"
