"""Target / stop-loss grid for the order-win gap-up SHORT, on real 5-minute candles.

Setup (same as the multi-year fade test): order-win filing made outside market hours, next
session opens 2%-9.5% above the previous close. Short at the 09:15 open (plus a 09:20 entry
variant), then for each target/stop pair walk the 5-minute candles: stop checked first if both
are touched in one candle; otherwise cover at the 15:20 candle's close. Costs 0.1%.

Yahoo keeps ~60 days of 5-minute candles, so this covers roughly the last 2 months.
"""
from __future__ import annotations

import datetime as dt
import json
import os

import pandas as pd

import backtest_orders as B

TARGETS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, None)      # None = no target, hold to 15:20
STOPS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, None)        # None = no stop
COST = 0.10
OUT = "orders_grid"


def short_trade(path: pd.DataFrame, entry: float, tgt, stp) -> float:
    for _, b in path.iterrows():
        if stp is not None and (b.High / entry - 1) * 100 >= stp:
            return -stp - COST
        if tgt is not None and (1 - b.Low / entry) * 100 >= tgt:
            return tgt - COST
    return (1 - float(path.Close.iloc[-1]) / entry) * 100 - COST


def main():
    os.makedirs(OUT, exist_ok=True)
    filings = B.fetch_filings(int(os.getenv("DAYS_BACK", "80")))
    prices = B.five_min(filings.symbol)
    trades, seen = [], set()
    for _, r in filings.iterrows():
        bars = prices.get(r.symbol)
        if bars is None:
            continue
        filed = r.filed.to_pydatetime() if hasattr(r.filed, "to_pydatetime") else r.filed
        if filed.weekday() < 5 and dt.time(9, 15) <= filed.time() <= dt.time(15, 30):
            continue  # only filings the market first sees at the next open
        days = sorted(set(bars.index.date))
        later = [d for d in days if d > filed.date() or (d == filed.date() and filed.time() < dt.time(9, 15))]
        if not later or (r.symbol, later[0]) in seen:
            continue
        day = later[0]
        seen.add((r.symbol, day))
        prior = bars[bars.index.date < day]
        today = bars[(bars.index.date == day) & (bars.index.time <= dt.time(15, 20))]
        if prior.empty or len(today) < 10:
            continue
        prev_c = float(prior.Close.iloc[-1])
        gap = (float(today.Open.iloc[0]) / prev_c - 1) * 100
        if not (2 <= gap < 9.5):
            continue
        for label, start in (("09:15", 0), ("09:20", 1)):
            path = today.iloc[start:]
            entry = float(path.Open.iloc[0])
            row = {"symbol": r.symbol, "session": str(day), "entry_at": label, "gap": round(gap, 2),
                   "max_up": round((path.High.max() / entry - 1) * 100, 2),
                   "max_down": round((1 - path.Low.min() / entry) * 100, 2)}
            for t in TARGETS:
                for s in STOPS:
                    row[f"T{t or 'none'}_S{s or 'none'}"] = round(short_trade(path, entry, t, s), 3)
            trades.append(row)
    df = pd.DataFrame(trades)
    csv = f"{OUT}/gap_short_grid.csv"
    df.to_csv(csv, index=False)
    if df.empty:
        B.tg("Target/stop grid: no gap-up order-win trades in the 5-minute window.")
        return

    L = [f"🎯 GAP-UP SHORT – TARGET / STOP TEST on 5-min candles ({df.session.min()} to {df.session.max()})"]
    res = {}
    for label, g in df.groupby("entry_at"):
        L.append(f"\nEntry at {label} ({len(g)} trades). Avg % per trade after costs | win %:")
        rows = []
        for t in TARGETS:
            for s in STOPS:
                col = f"T{t or 'none'}_S{s or 'none'}"
                rows.append((t, s, float(g[col].mean()), float((g[col] > 0).mean() * 100)))
        res[label] = rows
        rows.sort(key=lambda x: -x[2])
        for t, s, avg, win in rows[:8]:
            L.append(f"  Target {('-' + str(t) + '%') if t else 'none (3:20 exit)'} / Stop "
                     f"{('+' + str(s) + '%') if s else 'none'}: avg {avg:+.2f}% | win {win:.0f}%")
        L.append(f"  Typical move from entry: up {g.max_up.median():.1f}% / down {g.max_down.median():.1f}% (median)")
    with open(f"{OUT}/grid.json", "w") as f:
        json.dump({k: [list(x) for x in v] for k, v in res.items()}, f)
    L.append("\nSmall sample (~2 months). Pick a pair that is good AND has good neighbours, not the single best.")
    B.tg("\n".join(L), csv)


if __name__ == "__main__":
    main()
