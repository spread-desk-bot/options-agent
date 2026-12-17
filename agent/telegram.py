"""Telegram bot: send messages and read the owner's replies.

Only messages from TELEGRAM_CHAT_ID are acted on. Anyone else is ignored.
"""
from __future__ import annotations

import re
import time

import requests

API = "https://api.telegram.org/bot{token}/{method}"


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def _call(self, method: str, **data) -> dict:
        """Retries dropped connections and Telegram hiccups (5xx, 429) a few times before giving up."""
        for attempt in range(4):
            try:
                r = requests.post(API.format(token=self.token, method=method), json=data, timeout=20)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"Telegram {r.status_code}", response=r)
                r.raise_for_status()
                return r.json()
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if attempt == 3 or (code is not None and 400 <= code < 500 and code != 429):
                    raise
                time.sleep(2 * (attempt + 1))
        return {}

    def send(self, text: str) -> dict:
        """Returns a short delivery receipt (no token or chat id in it) for the dashboard."""
        if not self.enabled:
            print("[telegram disabled] would send:\n" + text + "\n")
            return {"status": "disabled", "token_set": bool(self.token), "chat_set": bool(self.chat_id)}
        last = {}
        for i in range(0, len(text), 3900):  # Telegram caps messages at 4096 characters
            last = self._call("sendMessage", chat_id=self.chat_id, text=text[i:i + 3900],
                              disable_web_page_preview=True)
        res = last.get("result") or {}
        return {"status": "sent" if last.get("ok") else "not ok", "message_id": res.get("message_id"),
                "chat_type": (res.get("chat") or {}).get("type")}

    def updates(self, offset: int | None) -> list[dict]:
        if not self.token:
            return []
        params = {"timeout": 0}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", **params).get("result", [])

    def my_messages(self, offset: int | None) -> tuple[list[str], int | None]:
        """Texts from the owner's chat, plus the next offset to store."""
        out, nxt = [], offset
        for u in self.updates(offset):
            nxt = u["update_id"] + 1
            msg = u.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) == self.chat_id and msg.get("text"):
                out.append(msg["text"].strip())
        return out, nxt


FILL_RE = re.compile(
    r"^filled\s+(?P<ticker>[A-Za-z]+)\s+(?P<strikes>[\d.]+/[\d.]+)\s+(?P<kind>put|call)s?\s+"
    r"(?P<credit>[\d.]+)(?:\s+x(?P<qty>\d+))?(?:\s+(?P<exp>\d{4}-\d{2}-\d{2}))?\s*$", re.I)
CONDOR_RE = re.compile(
    r"^filled\s+(?P<ticker>[A-Za-z]+)\s+condor\s+(?P<s>[\d.]+/[\d.]+/[\d.]+/[\d.]+)\s+(?P<credit>[\d.]+)"
    r"(?:\s+x(?P<qty>\d+))?(?:\s+(?P<exp>\d{4}-\d{2}-\d{2}))?\s*$", re.I)
CLOSE_RE = re.compile(r"^closed\s+(?P<who>[A-Za-z]+|\d+)\s+(?P<debit>[\d.]+)\s*$", re.I)
DEPOSIT_RE = re.compile(r"^deposit\s+\$?(?P<amt>[\d.]+)\s*$", re.I)
TICKER_RE = re.compile(r"^\$?(?P<t>[A-Za-z]{1,5})$")


def parse(text: str) -> dict:
    t = text.strip()
    low = t.lower()
    if low in ("help", "/help", "/start"):
        return {"cmd": "help"}
    if low in ("status", "/status"):
        return {"cmd": "status"}
    if m := FILL_RE.match(t):
        a, b = (float(x) for x in m["strikes"].split("/"))
        kind = m["kind"].lower()
        if kind == "put":
            short, long_ = max(a, b), min(a, b)
            legs = {"short_put": short, "long_put": long_}
            structure, direction = "bull_put", "bullish"
        else:
            short, long_ = min(a, b), max(a, b)
            legs = {"short_call": short, "long_call": long_}
            structure, direction = "bear_call", "bearish"
        return {"cmd": "fill", "ticker": m["ticker"].upper(), "structure": structure, "direction": direction,
                "legs": legs, "width": abs(a - b), "credit": float(m["credit"]),
                "qty": int(m["qty"] or 1), "expiration": m["exp"]}
    if m := CONDOR_RE.match(t):
        s = sorted(float(x) for x in m["s"].split("/"))
        legs = {"long_put": s[0], "short_put": s[1], "short_call": s[2], "long_call": s[3]}
        return {"cmd": "fill", "ticker": m["ticker"].upper(), "structure": "iron_condor", "direction": "neutral",
                "legs": legs, "width": max(s[1] - s[0], s[3] - s[2]), "credit": float(m["credit"]),
                "qty": int(m["qty"] or 1), "expiration": m["exp"]}
    if m := CLOSE_RE.match(t):
        who = m["who"]
        return {"cmd": "close", "id": int(who) if who.isdigit() else None,
                "ticker": None if who.isdigit() else who.upper(), "debit": float(m["debit"])}
    if m := DEPOSIT_RE.match(t):
        return {"cmd": "deposit", "amount": float(m["amt"])}
    if m := TICKER_RE.match(t):
        return {"cmd": "ticker", "ticker": m["t"].upper()}
    return {"cmd": "unknown", "text": t}


HELP = """Commands
status: open positions, P&L and risk
filled IWM 213/212 put 0.32: log a bull put fill (add x2 for 2 contracts, add 2027-01-08 if no ticket)
filled PLTR 205/206 call 0.36: log a bear call fill
filled SPY condor 555/560/590/595 1.10: log an iron condor fill
closed IWM 0.16: log a close at that debit
deposit 100: add money to the account
QQQ: quick read on any ticker
Replies are handled at the next check, within about 30 minutes during market hours."""
