"""Run every backtest on the downloaded bundle and write results to an output folder.

    python backtest/run_all.py <bundle folder[,second folder]> <output folder>
"""
from __future__ import annotations

import json
import sys
import time
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.common import load_bundle, score  # noqa: E402
from backtest import momentum_bt as M, zdte_bt as Z, swing_bt as S  # noqa: E402

B = None


def _init(folders):
    """Load one or more bundles (comma-separated folders) and merge them."""
    global B
    B = None
    for f in folders.split(","):
        b = load_bundle(f)
        if B is None:
            B = b
            continue
        for k in ("daily", "intraday", "options", "mom_daily", "mom_bars"):
            B.setdefault(k, {}).update(b.get(k, {}))


def _mom(p):
    return [{"params": {**p, "exit": ex}, **score(tr)} for ex, tr in M.run(B, p, M.EXITS).items()]


def _z(args):
    sym, p = args
    tr, used = Z.run(B, sym, p)
    return {"sym": sym, "params": {**p, "window": "-".join(p["window"])},
            "real_share": round(used[0] / max(sum(used), 1), 2), **score(tr)}


def main(folder, out):
    import itertools
    t0 = time.time()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    _init(folder)
    res = {"coverage": {
        "mom_symbol_days": len(B.get("mom_bars", {})),
        "mom_days": len({k.split("|")[1] for k in B.get("mom_bars", {})}),
        "spy_days": {iv: len(v) for iv, v in B["intraday"]["SPY"].items()},
        "option_days": {s: len(v) for s, v in B.get("options", {}).items()},
    }}

    # Live rules first, with their trades, so the current setup can be inspected.
    live_m = M.run(B, M.LIVE, ["ladder"])["ladder"]
    live_m_same_day = M.run(B, {**M.LIVE, "overnight": False}, ["ladder"])["ladder"]
    res["momentum_live"] = {"overnight": score(live_m), "same_day": score(live_m_same_day), "trades": live_m}
    res["zdte_live"] = {}
    for sym in [s for s in ["SPY", "QQQ"] if s in B["intraday"]]:
        tr, used = Z.run(B, sym, Z.LIVE)
        res["zdte_live"][sym] = {**score(tr), "real_share": round(used[0] / max(sum(used), 1), 2), "trades": tr}
    print("live done", round(time.time() - t0))

    keys = [k for k in M.GRID if k != "exit"]
    mp = [dict(zip(keys, c)) for c in itertools.product(*(M.GRID[k] for k in keys))
          if not (dict(zip(keys, c))["source"] == "closers" and dict(zip(keys, c))["min_gap"] != 0.04)]
    zk = list(Z.GRID)
    zp = [(s, dict(zip(zk, c))) for s in B["intraday"] for c in itertools.product(*(Z.GRID[k] for k in zk))]
    with Pool(2, initializer=_init, initargs=(folder,)) as pool:
        res["momentum_grid"] = [r for rows in pool.map(_mom, mp, chunksize=4) for r in rows]
        print("momentum grid", round(time.time() - t0))
        res["zdte_grid"] = pool.map(_z, zp, chunksize=8)
        print("0dte grid", round(time.time() - t0))

    res["swing"] = {"SPY": S.run(B, "SPY", use_ta=True)}
    for sym in ["QQQ", "IWM"] + [s for s in B["daily"] if s not in ("SPY", "QQQ", "IWM", "DIA", "VIX")]:
        try:
            res["swing"][sym] = S.run(B, sym, use_ta=False)
        except Exception as e:
            res["swing"][sym] = {"error": str(e)}
    print("swing", round(time.time() - t0))
    (out / "results.json").write_text(json.dumps(res))
    print("done", round(time.time() - t0))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
