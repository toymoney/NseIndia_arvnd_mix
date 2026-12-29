"""Backtest: what does a stock do after an NSE 'order win' filing?

Uses the same filter as the live order watcher in nse_alerts.py (announcement description
contains "bagging" or "receiving of order"), for the last ~55 trading days, because Yahoo
keeps only ~60 days of 5-minute candles.

For every filing (first one per stock per day):
  * Filed 09:15-15:10  -> entry at the open of the first 5-min candle starting >= filing + 2 min
                           (time for the alert to reach you).
  * Filed any other time -> entry at the next session's 09:15 open (the gap is recorded).
Then, until 15:25 that day:
  * did it reach +1%, +1.5%, +2%, +3% BEFORE falling -1%? (stop first if both in one candle)
  * best move (max high), worst move (min low), and the 15:25 close.
Buckets: in-market vs outside, how much the stock had already moved before entry, and the
order value as % of market cap (read from the filing text/PDF like the live alert does).

Run in GitHub Actions (NSE blocks most other networks): python backtest_orders.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time

os.environ.setdefault("TELEGRAM_TOKEN", "")
os.environ.setdefault("TELEGRAM_CHAT_ID", "")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import requests  # noqa: E402

import nse_alerts as N  # noqa: E402  (reuses its NSE session, filters and PDF reader)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DAYS_BACK = int(os.getenv("DAYS_BACK", "80"))          # calendar days; Yahoo 5m data covers ~60
PDF_BUDGET_SEC = int(os.getenv("PDF_BUDGET_SEC", "1800"))
ALERT_DELAY_MIN = 2
TARGETS = (1.0, 1.5, 2.0, 3.0)
STOP = 1.0
COST = 0.10   # % round trip, intraday (MIS)
OUT = "orders_backtest"


def log(m):
    print(f"[{dt.datetime.now(IST):%H:%M:%S}] {m}", flush=True)


def tg(text, path=None):
    tok, chat = os.getenv("TELEGRAM_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
    print(text)
    if not tok or not chat:
        return
    try:
        for i in range(0, len(text), 3900):
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": text[i:i + 3900]}, timeout=20)
        if path and os.path.exists(path):
            with open(path, "rb") as fh:
                requests.post(f"https://api.telegram.org/bot{tok}/sendDocument",
                              data={"chat_id": chat}, files={"document": fh}, timeout=60)
    except requests.RequestException as e:
        log(f"telegram failed: {type(e).__name__}")


# ---------- 1. order filings from NSE ----------
def fetch_filings(days_back: int = DAYS_BACK) -> pd.DataFrame:
    s = N.nse_session()
    end = dt.datetime.now(IST).date()
    start = end - dt.timedelta(days=days_back)
    rows, d = [], start
    while d <= end:
        e = min(d + dt.timedelta(days=6), end)
        path = (f"corporate-announcements?index=equities&from_date={d:%d-%m-%Y}&to_date={e:%d-%m-%Y}")
        for attempt in range(3):
            try:
                data = N.nse_get(s, path)
                break
            except Exception as ex:
                log(f"announcements {d}..{e} attempt {attempt + 1}: {type(ex).__name__} {ex}")
                N._nse_pw_dead = False
                s = N.nse_session(force_refresh=True)
                time.sleep(3)
        else:
            data = []
        if isinstance(data, dict):
            data = data.get("data", [])
        hits = [x for x in data if any(w in (x.get("desc") or "").lower() for w in N.ORDER_WORDS)]
        log(f"{d}..{e}: {len(data)} announcements, {len(hits)} order filings")
        rows += hits
        d = e + dt.timedelta(days=1)
        time.sleep(1.5)
    out = []
    for x in rows:
        t = N.filed_at(x)
        if t and x.get("symbol"):
            out.append({"symbol": x["symbol"], "filed": t, "text": (x.get("attchmntText") or "")[:500],
                        "pdf": x.get("attchmntFile") or ""})
    df = pd.DataFrame(out).drop_duplicates(["symbol", "filed"]).sort_values("filed")
    log(f"total order filings: {len(df)}")
    return df


# ---------- 2. order value vs market cap ----------
def share_count(sym: str):
    """Shares outstanding from Yahoo (NSE's quote API blocks cloud runners)."""
    try:
        import yfinance as yf
        t = yf.Ticker(sym + ".NS")
        n = None
        try:
            n = t.fast_info.get("shares")
        except Exception:
            pass
        if not n:
            n = (t.get_info() or {}).get("sharesOutstanding")
        return float(n) if n else None
    except Exception:
        return None
def add_order_size(df: pd.DataFrame) -> pd.DataFrame:
    s = N.nse_session()
    started, vals = time.time(), []
    shares = {}
    for _, r in df.iterrows():
        val = None
        info = N.parse_filing(r.text) if r.text else None
        if info and info["inr_cr"]:
            val = max(info["inr_cr"])
        elif r.pdf and time.time() - started < PDF_BUDGET_SEC:
            doc = N.pdf_text(r.pdf)
            if doc:
                info = N.parse_filing(doc)
                if info["inr_cr"]:
                    val = max(info["inr_cr"])
        vals.append(val)
        if r.symbol not in shares:
            shares[r.symbol] = share_count(r.symbol)
    df = df.copy()
    df["order_cr"] = vals
    df["shares"] = df.symbol.map(shares)
    log(f"order value found for {df.order_cr.notna().sum()}/{len(df)} filings; "
        f"share count for {df.shares.notna().sum()}/{len(df)}")
    return df


# ---------- 3. prices ----------
def five_min(symbols) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    out = {}
    syms = sorted(set(symbols))
    for i in range(0, len(syms), 20):
        batch = [s + ".NS" for s in syms[i:i + 20]]
        try:
            raw = yf.download(batch, period="60d", interval="5m", group_by="ticker", auto_adjust=False,
                              threads=False, progress=False, timeout=20)
        except Exception as e:
            log(f"yahoo batch failed: {e}")
            continue
        for t in batch:
            try:
                sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
                sub = sub[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "Close"])
                if sub.empty:
                    continue
                idx = sub.index.tz_localize("UTC") if sub.index.tz is None else sub.index
                sub.index = idx.tz_convert(IST)
                out[t[:-3]] = sub.sort_index()
            except Exception:
                pass
        time.sleep(0.5)
    log(f"5-min data for {len(out)}/{len(syms)} symbols")
    return out


def measure(bars: pd.DataFrame, filed: dt.datetime) -> dict | None:
    days = sorted(set(bars.index.date))
    t = filed + dt.timedelta(minutes=ALERT_DELAY_MIN)
    in_market = filed.weekday() < 5 and dt.time(9, 15) <= filed.time() <= dt.time(15, 10)
    if in_market and filed.date() in days:
        day = filed.date()
        today = bars[bars.index.date == day]
        after = today[today.index >= t]
        after = after[after.index.time <= dt.time(15, 10)]
        if after.empty:
            return None
        entry_ts = after.index[0]
    else:
        later = [d for d in days if d > filed.date() or (d == filed.date() and filed.time() < dt.time(9, 15))]
        if not later:
            return None
        day = later[0]
        today = bars[bars.index.date == day]
        if today.empty:
            return None
        entry_ts = today.index[0]
    prior = bars[bars.index.date < day]
    if prior.empty:
        return None
    prev_close = float(prior.Close.iloc[-1])
    path = today[(today.index >= entry_ts) & (today.index.time <= dt.time(15, 25))]
    entry = float(path.Open.iloc[0])
    if entry <= 0 or prev_close <= 0:
        return None
    up = (path.High / entry - 1) * 100
    dn = (path.Low / entry - 1) * 100
    res = {"session": str(day), "in_market": in_market, "entry_time": entry_ts.strftime("%H:%M"),
           "entry": round(entry, 2), "pre_move_pct": round((entry / prev_close - 1) * 100, 2),
           "gap_pct": round((float(today.Open.iloc[0]) / prev_close - 1) * 100, 2),
           "best_pct": round(float(up.max()), 2), "worst_pct": round(float(dn.min()), 2),
           "close_pct": round((float(path.Close.iloc[-1]) / entry - 1) * 100, 2),
           "best_30m_pct": round(float(up.iloc[:6].max()), 2)}
    for x in TARGETS:
        outcome, ret = "NONE", res["close_pct"]
        for u, d_ in zip(up, dn):
            if d_ <= -STOP:
                outcome, ret = "STOP", -STOP
                break
            if u >= x:
                outcome, ret = "TARGET", x
                break
        res[f"t{x:g}"] = outcome
        res[f"r{x:g}"] = round(ret - COST, 3)
    return res


# ---------- 4. summary ----------
def bucket_stats(g: pd.DataFrame) -> dict:
    out = {"n": int(len(g))}
    if g.empty:
        return out
    for x in TARGETS:
        out[f"hit{x:g}"] = round(float((g[f"t{x:g}"] == "TARGET").mean() * 100), 0)
        out[f"avg{x:g}"] = round(float(g[f"r{x:g}"].mean()), 2)
    out["best_med"] = round(float(g.best_pct.median()), 2)
    out["close_avg"] = round(float(g.close_pct.mean()), 2)
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    filings = fetch_filings()
    if filings.empty:
        tg("Order-win backtest: could not read NSE announcements (blocked or empty).")
        return
    filings = add_order_size(filings)
    prices = five_min(filings.symbol)
    rows = []
    seen = set()
    for _, r in filings.iterrows():
        b = prices.get(r.symbol)
        if b is None:
            continue
        m = measure(b, r.filed.to_pydatetime() if hasattr(r.filed, "to_pydatetime") else r.filed)
        if not m or (r.symbol, m["session"]) in seen:
            continue
        seen.add((r.symbol, m["session"]))
        mcap = r.shares * m["entry"] / 1e7 if r.shares and not np.isnan(r.shares) else None
        pct = (r.order_cr / mcap * 100) if (mcap and r.order_cr and not np.isnan(r.order_cr)) else None
        rows.append({"symbol": r.symbol, "filed": r.filed.strftime("%d-%b %H:%M"), **m,
                     "order_cr": r.order_cr, "mcap_cr": round(mcap, 0) if mcap else None,
                     "order_pct_mcap": round(pct, 2) if pct is not None else None})
    df = pd.DataFrame(rows)
    csv = f"{OUT}/order_filings_outcomes.csv"
    df.to_csv(csv, index=False)
    if df.empty:
        tg("Order-win backtest: no filings matched Yahoo price data.")
        return

    def pre_bucket(v):
        return "already down" if v < 0 else "0–2% up" if v < 2 else "2–5% up" if v < 5 else "5%+ up"

    def size_bucket(v):
        if v is None or pd.isna(v):
            return "value unknown"
        return "<1% of mcap" if v < 1 else "1–3%" if v < 3 else "3–10%" if v < 10 else "10%+ of mcap"

    df["pre_b"] = df.pre_move_pct.map(pre_bucket)
    df["size_b"] = df.order_pct_mcap.map(size_bucket)
    groups = {"ALL": df,
              "Filed in market hours": df[df.in_market],
              "Filed outside hours (buy 9:15)": df[~df.in_market]}
    for k, g in df.groupby("pre_b"):
        groups[f"Before entry: {k}"] = g
    for k, g in df.groupby("size_b"):
        groups[f"Order size: {k}"] = g
    summary = {k: bucket_stats(g) for k, g in groups.items()}
    with open(f"{OUT}/summary.json", "w") as f:
        json.dump(summary, f, indent=2)

    a = summary["ALL"]
    span = f"{df.session.min()} to {df.session.max()}"
    L = [f"🏗 ORDER-WIN ALERT BACKTEST ({span})",
         f"{a['n']} order filings measured from the moment the alert would reach you.",
         "Hit % = reached the target BEFORE a 1% fall, same day. Avg = per trade after 0.1% costs.", ""]
    for k, s in summary.items():
        if s["n"] < 5:
            continue
        L.append(f"{k} ({s['n']})")
        L.append(f"  +1%: hit {s['hit1']:.0f}% avg {s['avg1']}% | +1.5%: hit {s['hit1.5']:.0f}% avg {s['avg1.5']}% | "
                 f"+2%: hit {s['hit2']:.0f}% avg {s['avg2']}%")
        L.append(f"  typical best move {s['best_med']}% | avg at 3:25 PM {s['close_avg']}%")
    best = max(((k, x, s[f"avg{x:g}"]) for k, s in summary.items() if s["n"] >= 25 for x in TARGETS),
               key=lambda z: z[2])
    L += ["", f"Best combination with 25+ trades: {best[0]}, target +{best[1]:g}% / stop -1% → avg {best[2]}% per trade."]
    L.append("Positive avg = edge after costs; negative = loses money. ~2 months of data only. Research only.")
    tg("\n".join(L), csv)


if __name__ == "__main__":
    main()
