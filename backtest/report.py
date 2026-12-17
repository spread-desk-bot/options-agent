"""Summarize results.json: the live rules, then the variants that hold up.

A variant "holds up" when it has enough trades, positive expectancy in both halves of the
period, and a t-stat of at least 2 (unlikely to be luck). With hundreds of variants tested, a few
will look good by chance, so neighbours of a winner should look decent too.
"""
from __future__ import annotations

import json
import sys


def fmt(r):
    if not r or not r.get("n"):
        return "no trades"
    return (f"n={r['n']:>4} win={r['win_rate']:>5}% avgW={r['avg_win']:>5} avgL={r['avg_loss']:>6} "
            f"exp={r['expectancy']:>6}R t={r.get('t_stat')} pf={r.get('profit_factor')} "
            f"${r['usd']:>8} dd=${r['max_dd_usd']:>8} halves={r['first_half']}/{r['second_half']}")


def robust(rows, min_n=30, t=2.0):
    return [r for r in rows if r.get("n", 0) >= min_n and r["expectancy"] > 0 and r["first_half"] > 0
            and r["second_half"] > 0 and (r.get("t_stat") or 0) >= t]


def main(path, top=15):
    R = json.load(open(path))
    print("COVERAGE", R["coverage"])
    print("\nMOMENTUM, live rules (overnight):", fmt(R["momentum_live"]["overnight"]))
    print("MOMENTUM, live rules (same day): ", fmt(R["momentum_live"]["same_day"]))
    for s, r in R["zdte_live"].items():
        print(f"0DTE live {s}: real-price share {r['real_share']}:", fmt(r))
    mg = R["momentum_grid"]
    print(f"\nMOMENTUM grid: {len(mg)} variants, {len(robust(mg))} hold up (n>=30, t>=2, both halves +)")
    for r in sorted(mg, key=lambda r: -(r.get("t_stat") or -9))[:top]:
        print(" ", fmt(r), r["params"])
    zg = R["zdte_grid"]
    for sym in sorted({r["sym"] for r in zg}):
        rows = [r for r in zg if r["sym"] == sym]
        print(f"\nINTRADAY {sym}: {len(rows)} variants, {len(robust(rows, 25))} hold up")
        for r in sorted(rows, key=lambda r: -(r.get("t_stat") or -9))[:top]:
            print(" ", fmt(r), r["params"], "real", r["real_share"])
    print("\nSWING (daily)")
    for sym, sigs in R["swing"].items():
        if "error" in sigs:
            continue
        for name, s in sigs.items():
            best = []
            for k in ("debit", "credit", "long_opt_50_100", "long_opt_35_70", "long_opt_hold10"):
                x = s.get(k) or {}
                if x.get("n"):
                    best.append(f"{k}:{x['expectancy']:+.2f}R/t{x.get('t_stat')}/n{x['n']}")
            f10 = s["fwd"].get("10") or s["fwd"].get(10) or {}
            print(f"  {sym:5} {name:24} fwd10 hit {f10.get('hit')}% avg {f10.get('avg_pct')}% | " + "  ".join(best))


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 15)
