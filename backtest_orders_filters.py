"""Candle filters for the order-win gap-up SHORT: can any of them push the win rate to ~90%?

Sample A (the strategy): order-win filing outside market hours, next open +2% to +9.5%.
Sample B (control): any +2% to +9.5% gap-up in 200 liquid stocks (data/liquid_universe.json)
on days without an order filing. A filter that helps A but not B is probably luck.

Features from the first two 5-minute candles (C1 = 09:15, C2 = 09:20). Entry is the open of
the 09:25 candle (so both candles are known). For every filter and every target/stop pair:
stop first if both touched in one candle, else cover at the 15:20 close. Costs 0.1%.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import os

import pandas as pd

import backtest_orders as B

PAIRS = [(1.0, 2.0), (1.0, 3.0), (1.5, 3.0), (2.0, 3.0), (3.0, 3.0), (None, 3.0)]
COST = 0.10
OUT = "orders_filters"
MIN_N = 12


def short_trade(path, entry, tgt, stp):
    for h, low in zip(path.High.to_numpy(), path.Low.to_numpy()):
        if (h / entry - 1) * 100 >= stp:
            return -stp - COST
        if tgt is not None and (1 - low / entry) * 100 >= tgt:
            return tgt - COST
    return (1 - float(path.Close.iloc[-1]) / entry) * 100 - COST


def features(today: pd.DataFrame, prev_close: float) -> dict | None:
    if len(today) < 12:
        return None
    c1, c2 = today.iloc[0], today.iloc[1]
    gap = (float(c1.Open) / prev_close - 1) * 100
    if not (2 <= gap < 9.5):
        return None
    tp = (today.High + today.Low + today.Close) / 3
    v = today.Volume.iloc[:2]
    vwap = float((tp.iloc[:2] * v).sum() / v.sum()) if v.sum() > 0 else float(tp.iloc[:2].mean())
    path = today.iloc[2:]
    path = path[path.index.time <= dt.time(15, 20)]
    entry = float(path.Open.iloc[0])
    f = {
        "gap": round(gap, 2),
        "C1 red": bool(c1.Close < c1.Open),
        "C1 green": bool(c1.Close >= c1.Open),
        "C1 long upper wick": bool((c1.High - max(c1.Open, c1.Close)) > abs(c1.Close - c1.Open)),
        "C2 vol > C1 vol": bool(c2.Volume > c1.Volume),
        "C2 vol <= C1 vol": bool(c2.Volume <= c1.Volume),
        "C2 made new high (above C1 high)": bool(c2.High > c1.High),
        "C2 no new high": bool(c2.High <= c1.High),
        "C2 close below C1 low": bool(c2.Close < c1.Low),
        "C2 close below C1 open": bool(c2.Close < c1.Open),
        "C2 red": bool(c2.Close < c2.Open),
        "Price below VWAP at 9:25": bool(entry < vwap),
        "Gap 2-5%": bool(gap < 5),
        "Gap 5-9.5%": bool(gap >= 5),
        "Still above prev close at 9:25": bool(entry > prev_close),
    }
    for t, s in PAIRS:
        f[f"r_{t}_{s}"] = round(short_trade(path, entry, t, s), 3)
    return f


def build(bars: pd.DataFrame, day) -> dict | None:
    prior = bars[bars.index.date < day]
    today = bars[bars.index.date == day]
    if prior.empty or today.empty:
        return None
    return features(today, float(prior.Close.iloc[-1]))


FILTERS = ["C1 red", "C1 green", "C1 long upper wick", "C2 vol > C1 vol", "C2 vol <= C1 vol",
           "C2 made new high (above C1 high)", "C2 no new high", "C2 close below C1 low",
           "C2 close below C1 open", "C2 red", "Price below VWAP at 9:25", "Gap 2-5%", "Gap 5-9.5%",
           "Still above prev close at 9:25"]


def evaluate(df: pd.DataFrame, mask_names: tuple[str, ...]):
    g = df
    for m in mask_names:
        g = g[g[m]]
    out = {}
    for t, s in PAIRS:
        col = f"r_{t}_{s}"
        out[(t, s)] = (len(g), float((g[col] > 0).mean() * 100) if len(g) else 0.0,
                       float(g[col].mean()) if len(g) else 0.0)
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    filings = B.fetch_filings(int(os.getenv("DAYS_BACK", "80")))
    uni = [r["symbol"] for r in json.load(open("data/liquid_universe.json"))["scan_symbols"]]
    prices = B.five_min(list(filings.symbol) + uni)

    order_days, A = set(), []
    for _, r in filings.iterrows():
        bars = prices.get(r.symbol)
        filed = r.filed.to_pydatetime() if hasattr(r.filed, "to_pydatetime") else r.filed
        if bars is None:
            continue
        days = sorted(set(bars.index.date))
        for d in days:
            if d >= filed.date():
                order_days.add((r.symbol, d))
                break
        if filed.weekday() < 5 and dt.time(9, 15) <= filed.time() <= dt.time(15, 30):
            continue
        later = [d for d in days if d > filed.date() or (d == filed.date() and filed.time() < dt.time(9, 15))]
        if not later:
            continue
        f = build(bars, later[0])
        if f and all(not (a["symbol"] == r.symbol and a["session"] == str(later[0])) for a in A):
            A.append({"symbol": r.symbol, "session": str(later[0]), **f})
    Bc = []
    for sym in uni:
        bars = prices.get(sym)
        if bars is None:
            continue
        for d in sorted(set(bars.index.date))[1:]:
            if (sym, d) in order_days:
                continue
            f = build(bars, d)
            if f:
                Bc.append({"symbol": sym, "session": str(d), **f})
    A, Bc = pd.DataFrame(A), pd.DataFrame(Bc)
    A.to_csv(f"{OUT}/order_gapups.csv", index=False)
    Bc.to_csv(f"{OUT}/control_gapups.csv", index=False)
    B.log(f"order gap-ups: {len(A)}, control gap-ups: {len(Bc)}")
    if A.empty:
        B.tg("Filter test: no order-win gap-ups found.")
        return

    combos = [()] + [(f,) for f in FILTERS] + list(itertools.combinations(FILTERS, 2))
    rows = []
    for c in combos:
        ea = evaluate(A, c)
        eb = evaluate(Bc, c) if not Bc.empty else {}
        for pair, (n, win, avg) in ea.items():
            if n < MIN_N:
                continue
            nb, winb, avgb = eb.get(pair, (0, 0.0, 0.0))
            rows.append({"filter": " + ".join(c) or "NO FILTER", "target": pair[0], "stop": pair[1],
                         "n": n, "win": round(win, 1), "avg": round(avg, 2),
                         "ctrl_n": nb, "ctrl_win": round(winb, 1), "ctrl_avg": round(avgb, 2)})
    res = pd.DataFrame(rows)
    res.to_csv(f"{OUT}/filter_results.csv", index=False)

    def line(r):
        t = f"-{r.target:g}%" if pd.notna(r.target) else "3:20 exit"
        return (f"• {r['filter']} | T {t} / S +{r.stop:g}% → {r.n} trades, win {r.win:.0f}%, avg {r.avg:+.2f}% "
                f"| control: {r.ctrl_n} trades, win {r.ctrl_win:.0f}%, avg {r.ctrl_avg:+.2f}%")

    base = res[res["filter"] == "NO FILTER"]
    L = [f"🔬 GAP-UP SHORT – CANDLE FILTER TEST (entry 9:25, {A.session.min()} to {A.session.max()})",
         f"Order-news gap-ups: {len(A)} | control (other gap-ups, 200 liquid stocks): {len(Bc)}", "",
         "No filter:"]
    L += [line(r) for _, r in base.iterrows()]
    single = res[res["filter"].str.count(r"\+") == 0]
    single = single[single["filter"] != "NO FILTER"]
    for name in ("C2 vol > C1 vol", "C2 vol <= C1 vol", "C2 made new high (above C1 high)", "C2 no new high",
                 "C2 close below C1 low", "C2 close below C1 open"):
        sub = single[(single["filter"] == name) & (single.target == 1.5) & (single.stop == 3.0)]
        if not sub.empty:
            if name == "C2 vol > C1 vol":
                L += ["", "Your ideas (target -1.5% / stop +3%):"]
            L.append(line(sub.iloc[0]))
    hi = res[(res.win >= 85) & (res.avg > 0)].sort_values(["win", "avg"], ascending=False)
    robust = hi[(hi.ctrl_n >= 30) & (hi.ctrl_avg > 0)]
    L += ["", f"85%+ win with positive avg ({len(hi)} found, {len(robust)} also positive on control):"]
    L += [line(r) for _, r in (robust if len(robust) else hi).head(8).iterrows()] or ["  none"]
    best_avg = res[res.n >= 20].sort_values("avg", ascending=False).head(5)
    L += ["", "Highest average profit (20+ trades):"] + [line(r) for _, r in best_avg.iterrows()]
    L.append("\nHigh win % with a small target means small wins and bigger losses; check avg too. ~2 months only.")
    B.tg("\n".join(L), f"{OUT}/filter_results.csv")


if __name__ == "__main__":
    main()
