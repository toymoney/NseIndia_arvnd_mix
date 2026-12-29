"""Exit management for the order-win gap-up SHORT: can the win rate reach ~85%?

Same sample as backtest_orders_filters.py (order filing outside market hours, next open
+2% to +9.5%). Entries at 09:25 (after 2 candles) and 09:30 (after 3). Filters:
  ALL | VOL: 2nd candle volume <= 1st | VOL+VWAP: also below VWAP at entry
Exits (stop checked first in a candle; costs 0.1%; cover at 15:20 if still open):
  T2/S3        target -2%, stop +3%
  T1.5/S3      target -1.5%, stop +3%
  T2/S3+BE     after a 1% move in favour, stop moves to entry (+0.1% buffer)
  HALF1+T2     book half at -1%, stop on the rest moves to entry, rest targets -2%
  HALF1+EOD    book half at -1%, stop on the rest moves to entry, rest held to 15:20
  T2/S4        target -2%, stop +4%
A 'win' is any trade that ends with net profit > 0 after costs.
"""
from __future__ import annotations

import datetime as dt
import os

import pandas as pd

import backtest_orders as B

COST = 0.10
OUT = "orders_exits"


def run_exit(path: pd.DataFrame, entry: float, kind: str) -> float:
    H, L = path.High.to_numpy(), path.Low.to_numpy()
    last = float(path.Close.iloc[-1])
    up = lambda h: (h / entry - 1) * 100          # noqa: E731  adverse move %
    dn = lambda low: (1 - low / entry) * 100      # noqa: E731  favourable move %
    eod = (1 - last / entry) * 100

    if kind in ("T2/S3", "T1.5/S3", "T2/S4"):
        tgt = 1.5 if kind == "T1.5/S3" else 2.0
        stp = 4.0 if kind == "T2/S4" else 3.0
        for h, low in zip(H, L):
            if up(h) >= stp:
                return -stp - COST
            if dn(low) >= tgt:
                return tgt - COST
        return eod - COST

    if kind == "T2/S3+BE":
        stp = 3.0
        for h, low in zip(H, L):
            if up(h) >= stp:
                return -stp - COST
            if dn(low) >= 2.0:
                return 2.0 - COST
            if dn(low) >= 1.0:
                stp = -0.1  # stop now at entry minus tiny buffer (locks ~0.1%)
        return eod - COST

    if kind in ("HALF1+T2", "HALF1+EOD"):
        half_done, stp, booked = False, 3.0, 0.0
        for h, low in zip(H, L):
            if up(h) >= stp:
                rest = -stp
                return (booked + rest * (0.5 if half_done else 1.0)) - COST
            if not half_done and dn(low) >= 1.0:
                half_done, booked, stp = True, 0.5 * 1.0, 0.0
            if half_done and kind == "HALF1+T2" and dn(low) >= 2.0:
                return booked + 0.5 * 2.0 - COST
        return (booked + eod * (0.5 if half_done else 1.0)) - COST
    raise ValueError(kind)


EXITS = ["T2/S3", "T1.5/S3", "T2/S3+BE", "HALF1+T2", "HALF1+EOD", "T2/S4"]


def main():
    os.makedirs(OUT, exist_ok=True)
    filings = B.fetch_filings(int(os.getenv("DAYS_BACK", "80")))
    prices = B.five_min(filings.symbol)
    rows, seen = [], set()
    for _, r in filings.iterrows():
        bars = prices.get(r.symbol)
        filed = r.filed.to_pydatetime() if hasattr(r.filed, "to_pydatetime") else r.filed
        if bars is None or (filed.weekday() < 5 and dt.time(9, 15) <= filed.time() <= dt.time(15, 30)):
            continue
        days = sorted(set(bars.index.date))
        later = [d for d in days if d > filed.date() or (d == filed.date() and filed.time() < dt.time(9, 15))]
        if not later or (r.symbol, later[0]) in seen:
            continue
        day = later[0]
        seen.add((r.symbol, day))
        prior = bars[bars.index.date < day]
        today = bars[(bars.index.date == day) & (bars.index.time <= dt.time(15, 20))]
        if prior.empty or len(today) < 12:
            continue
        prev_c = float(prior.Close.iloc[-1])
        gap = (float(today.Open.iloc[0]) / prev_c - 1) * 100
        if not (2 <= gap < 9.5):
            continue
        c1, c2 = today.iloc[0], today.iloc[1]
        for label, k in (("09:25", 2), ("09:30", 3)):
            known = today.iloc[:k]
            tp = (known.High + known.Low + known.Close) / 3
            vwap = float((tp * known.Volume).sum() / known.Volume.sum()) if known.Volume.sum() > 0 else float(tp.mean())
            path = today.iloc[k:]
            entry = float(path.Open.iloc[0])
            row = {"symbol": r.symbol, "session": str(day), "entry_at": label, "gap": round(gap, 2),
                   "VOL": bool(c2.Volume <= c1.Volume), "VWAP": bool(entry < vwap)}
            if k == 3:
                row["VOL"] = row["VOL"] and bool(today.iloc[2].Volume <= c1.Volume)
            for e in EXITS:
                row[e] = round(run_exit(path, entry, e), 3)
            rows.append(row)
    df = pd.DataFrame(rows)
    df.to_csv(f"{OUT}/exit_tests.csv", index=False)
    if df.empty:
        B.tg("Exit test: no trades.")
        return
    L = [f"🧪 GAP-UP SHORT – EXIT TEST ({df.session.min()} to {df.session.max()})",
         "Win = trade ends in profit after costs. Avg = % per trade.", ""]
    for label, g0 in df.groupby("entry_at"):
        for fname, g in (("ALL", g0), ("VOL ok", g0[g0.VOL]), ("VOL ok + below VWAP", g0[g0.VOL & g0.VWAP])):
            if len(g) < 10:
                continue
            L.append(f"Entry {label} | {fname} ({len(g)} trades)")
            for e in EXITS:
                L.append(f"  {e:<10} win {float((g[e] > 0).mean() * 100):.0f}% | avg {g[e].mean():+.2f}%")
        L.append("")
    L.append("VOL ok = 2nd candle volume <= 1st (for 9:30 also 3rd <= 1st). ~2 months of data only.")
    B.tg("\n".join(L), f"{OUT}/exit_tests.csv")


if __name__ == "__main__":
    main()
