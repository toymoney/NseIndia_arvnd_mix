"""Multi-year test: do stocks FADE on the day after an NSE order-win filing?

Takes every order filing (same filter as the live watcher) made OUTSIDE market hours
(after 15:30, before 09:15, or on holidays) over the last YEARS years. The trade is on the
next session, using daily candles:

  SHORT at 09:15 open -> cover at the close (intraday short, MIS)
    * no stop
    * stop 2% above the open  (if the day's high reaches it, loss = 2%)
    * stop 1% above the open
  LONG at 09:15 open -> sell at the close (for comparison)

Costs 0.1% per trade. Buckets by opening gap, order size vs market cap, and year.
Opens at or above +9.5% are reported separately: stocks locked near upper circuit often
cannot be shorted, and many small stocks (T2T/BE/SME) cannot be shorted intraday at all.

Run in GitHub Actions: python backtest_orders_fade.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time

import numpy as np
import pandas as pd

import backtest_orders as B
import nse_alerts as N

YEARS = float(os.getenv("YEARS", "5"))
COST = 0.10
OUT = "orders_fade"


def daily(symbols) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    out, syms = {}, sorted(set(symbols))
    period = f"{int(np.ceil(YEARS)) + 1}y"
    for i in range(0, len(syms), 25):
        batch = [s + ".NS" for s in syms[i:i + 25]]
        try:
            raw = yf.download(batch, period=period, interval="1d", group_by="ticker", auto_adjust=False,
                              threads=False, progress=False, timeout=30)
        except Exception as e:
            B.log(f"yahoo batch failed: {e}")
            continue
        for t in batch:
            try:
                sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
                sub = sub[["Open", "High", "Low", "Close"]].dropna()
                sub = sub[(sub.Open > 0) & (sub.High >= sub.Low)]
                if len(sub) > 5:
                    sub.index = pd.to_datetime(sub.index).tz_localize(None).normalize()
                    out[t[:-3]] = sub
            except Exception:
                pass
        time.sleep(0.5)
    B.log(f"daily data for {len(out)}/{len(syms)} symbols")
    return out


def trade_day(df: pd.DataFrame, filed: dt.datetime):
    """Index of the first session the market could react at the open, or None."""
    in_market = filed.weekday() < 5 and dt.time(9, 15) <= filed.time() <= dt.time(15, 30)
    if in_market:
        return None
    d = pd.Timestamp(filed.date())
    if filed.time() < dt.time(9, 15):
        pos = df.index.searchsorted(d, side="left")
    else:
        pos = df.index.searchsorted(d, side="right")
    return pos if 0 < pos < len(df) else None


def stats(g: pd.DataFrame) -> dict:
    if g.empty:
        return {"n": 0}
    out = {"n": int(len(g))}
    for k in ("short_nostop", "short_stop2", "short_stop1", "long"):
        s = g[k]
        out[k] = {"avg": round(float(s.mean()), 2), "win": round(float((s > 0).mean() * 100), 0),
                  "median": round(float(s.median()), 2)}
    out["gap_avg"] = round(float(g.gap.mean()), 2)
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    filings = B.fetch_filings(int(YEARS * 365.25))
    if filings.empty:
        B.tg("Order-win fade test: could not read NSE announcements.")
        return
    filings = filings.copy()
    vals = []
    for t in filings.text:
        info = N.parse_filing(t) if t else None
        vals.append(max(info["inr_cr"]) if info and info["inr_cr"] else None)
    filings["order_cr"] = vals
    prices = daily(filings.symbol)
    shares = {s: B.share_count(s) for s in prices}
    rows, seen = [], set()
    for _, r in filings.iterrows():
        df = prices.get(r.symbol)
        if df is None:
            continue
        filed = r.filed.to_pydatetime() if hasattr(r.filed, "to_pydatetime") else r.filed
        i = trade_day(df, filed)
        if i is None or (r.symbol, i) in seen:
            continue
        seen.add((r.symbol, i))
        prev_c = float(df.Close.iloc[i - 1])
        o, h, c = float(df.Open.iloc[i]), float(df.High.iloc[i]), float(df.Close.iloc[i])
        # skip broken data (e.g. corporate actions): >40% gaps
        gap = (o / prev_c - 1) * 100
        if abs(gap) > 40:
            continue
        oc = (c / o - 1) * 100
        up = (h / o - 1) * 100
        sh = shares.get(r.symbol)
        mcap = sh * prev_c / 1e7 if sh else None
        pct = (r.order_cr / mcap * 100) if (mcap and r.order_cr and not pd.isna(r.order_cr)) else None
        rows.append({
            "symbol": r.symbol, "filed": filed.strftime("%Y-%m-%d %H:%M"), "session": str(df.index[i].date()),
            "year": df.index[i].year, "gap": round(gap, 2), "open_to_close": round(oc, 2),
            "high_from_open": round(up, 2),
            "short_nostop": round(-oc - COST, 3),
            "short_stop2": round((-2.0 if up >= 2 else -oc) - COST, 3),
            "short_stop1": round((-1.0 if up >= 1 else -oc) - COST, 3),
            "long": round(oc - COST, 3),
            "order_pct_mcap": round(pct, 2) if pct is not None else None,
        })
    df = pd.DataFrame(rows)
    csv = f"{OUT}/order_fade_trades.csv"
    df.to_csv(csv, index=False)
    if df.empty:
        B.tg("Order-win fade test: no trades measured.")
        return

    def gap_b(v):
        return ("gap down" if v < 0 else "gap 0–2%" if v < 2 else "gap 2–5%" if v < 5
                else "gap 5–9.5%" if v < 9.5 else "gap 9.5%+ (often unshortable)")

    def size_b(v):
        if v is None or pd.isna(v):
            return "order value not in filing text"
        return "order <3% of mcap" if v < 3 else "order 3–10% of mcap" if v < 10 else "order 10%+ of mcap"

    df["gap_b"] = df.gap.map(gap_b)
    df["size_b"] = df.order_pct_mcap.map(size_b)
    tradable = df[df.gap < 9.5]
    groups = {"ALL (open below +9.5%)": tradable}
    for k, g in df.groupby("gap_b"):
        groups[k] = g
    for k, g in tradable.groupby("size_b"):
        groups[k] = g
    for k, g in tradable.groupby("year"):
        groups[f"Year {k}"] = g
    gap_up = tradable[tradable.gap >= 2]
    for k, g in gap_up.groupby("year"):
        groups[f"Gap-up 2–9.5%, year {k}"] = g
    summary = {k: stats(g) for k, g in groups.items()}
    with open(f"{OUT}/summary.json", "w") as f:
        json.dump(summary, f, indent=2)

    L = [f"🔻 ORDER-WIN FADE TEST ({df.session.min()} to {df.session.max()})",
         f"{len(df)} filings made outside market hours. Trade on the next day: open → close.",
         "Short = profit if the stock falls from the open. Avg per trade after 0.1% costs.", ""]
    for k, s in summary.items():
        if s["n"] < 15:
            continue
        a, b2, b1, lg = s["short_nostop"], s["short_stop2"], s["short_stop1"], s["long"]
        L.append(f"{k} ({s['n']}, avg gap {s['gap_avg']}%)")
        L.append(f"  SHORT no stop: avg {a['avg']}% win {a['win']:.0f}% | 2% stop: avg {b2['avg']}% | "
                 f"1% stop: avg {b1['avg']}% | LONG: avg {lg['avg']}%")
    L += ["", "Positive SHORT avg in every year = a real fade. Mixed years = no reliable edge.",
          "Many small stocks can't be shorted intraday (T2T/BE/SME). Research only."]
    B.tg("\n".join(L), csv)


if __name__ == "__main__":
    main()
