"""Optional Claude summary on top of the rule-based report.

The facts, tickets and alerts are always produced by plain code. When an
Anthropic API key is set, Claude adds a short plain-English read at the top.
Without a key, or if the call fails, the report goes out without it.
"""
from __future__ import annotations

import requests

PROMPT = """You are the main agent of a credit spread trading desk, writing a short note to the owner,
who places every trade himself on Robinhood. Using only the report below, write 3 to 5 sentences:
what matters most today, what (if anything) to act on and any risk to watch.
Rules: do not invent numbers, tickers or levels that are not in the report. Do not change or
override any rule decision in the report. No em dashes, no Oxford commas, no emoji, no headers.
Conversational but professional. Plain text only.

REPORT:
{report}"""


def summarize(report: str, api_key: str, model: str) -> str | None:
    if not api_key:
        return None
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": 400,
                  "messages": [{"role": "user", "content": PROMPT.format(report=report)}]},
            timeout=60,
        )
        r.raise_for_status()
        parts = r.json().get("content", [])
        text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
        return text.replace("—", ", ") or None
    except Exception as e:
        print(f"[writer] Claude summary skipped: {e}")
        return None
