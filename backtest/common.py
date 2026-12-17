"""Shared pieces for the backtests: loading the bundle and scoring a list of trades."""
from __future__ import annotations

import base64
import gzip
import json
import math
import os
from pathlib import Path


def load_bundle(folder: str, key_path: str | None = None) -> dict:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key_path = key_path or os.environ.get("BT_KEY", "/home/claude/btkeys/bt_key.pem")
    priv = serialization.load_pem_private_key(Path(key_path).read_bytes(), None)
    k = priv.decrypt(base64.b64decode(Path(folder, "bundle.key").read_bytes()),
                     padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return json.loads(gzip.decompress(Fernet(k).decrypt(Path(folder, "bundle.enc").read_bytes())))


def bars_dicts(rows):
    """[date/time, o, h, l, c, v] rows -> dicts the agent's TA code reads."""
    return [{"date": r[0], "time": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]}
            for r in rows]


def score(trades: list[dict], key: str = "r") -> dict:
    """trades carry an R multiple (key) and a dollar P&L ('usd') and a 'day'."""
    n = len(trades)
    if not n:
        return {"n": 0}
    rs = [t[key] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gross_w, gross_l = sum(wins), -sum(losses)
    usd = [t.get("usd", 0.0) for t in trades]
    eq, peak, dd = 0.0, 0.0, 0.0
    for u in sorted(zip([t["day"] for t in trades], usd)):
        eq += u[1]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    half = n // 2
    by_day = sorted(trades, key=lambda t: t["day"])
    first = sum(t[key] for t in by_day[:half]) / max(half, 1)
    second = sum(t[key] for t in by_day[half:]) / max(n - half, 1)
    mean = sum(rs) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    return {
        "n": n, "win_rate": round(100 * len(wins) / n, 1),
        "avg_win": round(gross_w / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_l / len(losses), 2) if losses else 0.0,
        "expectancy": round(mean, 3),
        "t_stat": round(mean / (sd / math.sqrt(n)), 2) if sd > 0 else None,
        "profit_factor": round(gross_w / gross_l, 2) if gross_l > 0 else None,
        "usd": round(sum(usd), 2), "max_dd_usd": round(dd, 2),
        "first_half": round(first, 3), "second_half": round(second, 3),
    }
