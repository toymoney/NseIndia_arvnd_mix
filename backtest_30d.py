"""
30-Day Intraday Backtest matching gainer_beta.py 1-for-1:
Mid/Small-cap (₹3-15 Cr early turnover, non-Large Cap) + Open≈Low + VWAP (+1% to +3%) + EP Quality/Value.
"""
import csv
import io
import requests
import pandas as pd
import yfinance as yf

MAX_ALERTS_PER_DAY = 2
MIN_TURNOVER_CR = 3.0
MAX_TURNOVER_CR = 15.0
MAX_MCAP_CR = 20000.0
MIN_VWAP_PCT = 1.0
MAX_VWAP_PCT = 3.0
TARGET_1_PCT = 3.0
TARGET_2_PCT = 5.0
SL_FROM_ENTRY_PCT = 1.5  # fixed -1.5% SL from entry
USE_EP_FILTER = True

EP_API = "https://uapi.equitypandit.com/serve/api/v1/market-scans/stocks"
_ep_cache = {}


def get_nse_universe():
    """Fetch Nifty 500 + Nifty Smallcap 250 symbols (large-caps excluded via EP/turnover)."""
    urls = [
        "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
        "https://www.niftyindices.com/IndexConstituent/ind_niftysmallcap250list.csv",
    ]
    syms = set()
    headers = {"User-Agent": "Mozilla/5.0"}
    for u in urls:
        try:
            r = requests.get(u, headers=headers, timeout=15)
            if r.status_code == 200 and "Symbol" in r.text:
                df = pd.read_csv(io.StringIO(r.text))
                syms.update(df["Symbol"].dropna().astype(str).str.strip().tolist())
        except Exception as e:
            print(f"Warning: could not fetch {u}: {e}")
    syms.update(["SAKSOFT", "SOLEX", "NDLVENTURE", "CARRARO", "TRIVENI", "IVALUE", "PARAS", "KSHINTL", "REFEX", "INDIGOPNTS"])
    syms = sorted(s for s in syms if s and s.isalnum())
    print(f"Loaded {len(syms)} NSE symbols for 30-day 5m backtest.")
    return syms


def check_ep_quality_value(sym):
    if not USE_EP_FILTER:
        return True, None, None, None
    if sym in _ep_cache:
        return _ep_cache[sym]
    res = (False, None, None, None)
    try:
        r = requests.get(EP_API, params={"search": sym}, timeout=10)
        matches = [x for x in (r.json().get("data") or {}).get("dataList", [])
                   if str(x.get("symbol", "")).upper() == sym.upper()]
        if len(matches) == 1:
            m0 = matches[0]
            cap_type = str(m0.get("capType") or m0.get("marketCapCategory") or "").lower()
            mcap = m0.get("mcap") or m0.get("marketCap")
            if "large" in cap_type or (mcap is not None and float(mcap) > MAX_MCAP_CR):
                _ep_cache[sym] = (False, None, None, None)
                return _ep_cache[sym]
            code = m0["coCode"]
            rr = requests.get(f"{EP_API}/{code}/ratings", timeout=10).json().get("data") or {}
            fund = (rr.get("fundamental") or {}).get("rating")
            pillars = {}
            for sec in ("fundamental", "technical"):
                for p in ((rr.get(sec) or {}).get("breakdown") or {}).get("pillars", []):
                    if p.get("score") is not None:
                        pillars[p["label"]] = round(float(p["score"]), 1)
            f_sc = round(float(fund), 2) if fund is not None else None
            val_sc = pillars.get("Valuation")
            prof_sc = pillars.get("Profitability")
            ok = bool(
                f_sc is not None and val_sc is not None and (
                    (f_sc >= 6.0 and val_sc >= 1.5)
                    or (f_sc >= 7.5 and (prof_sc or 0) >= 1.8 and val_sc >= 1.4)
                )
            )
            res = (ok, f_sc, val_sc, prof_sc)
    except Exception:
        pass
    _ep_cache[sym] = res
    return res


def run_backtest():
    syms = get_nse_universe()
    tickers = [f"{s}.NS" for s in syms]

    print("Downloading 1-month daily bars to pre-filter days with >= +5% intraday high...")
    daily = yf.download(tickers, period="2mo", interval="1d", group_by="ticker", progress=False, threads=True)

    active_syms = []
    prev_close_map = {}
    for sym in syms:
        tk = f"{sym}.NS"
        try:
            df = daily[tk].dropna(subset=["Open", "High", "Close"])
            if len(df) < 5:
                continue
            df = df.copy()
            df["prev_close"] = df["Close"].shift(1)
            recent = df.tail(25)
            for idx, row in recent.iterrows():
                if pd.notna(row["prev_close"]) and row["prev_close"] > 0:
                    prev_close_map[(sym, idx.strftime("%Y-%m-%d"))] = float(row["prev_close"])
            max_move = ((recent["High"] - recent["prev_close"]) / recent["prev_close"] * 100).max()
            if pd.notna(max_move) and max_move >= 5.0:
                active_syms.append(sym)
        except Exception:
            continue

    print(f"Pre-filtered to {len(active_syms)} stocks with >= +5% intraday spikes. Downloading 5-min bars (1mo)...")
    raw_candidates = []

    for i in range(0, len(active_syms), 50):
        batch = active_syms[i:i + 50]
        btk = [f"{s}.NS" for s in batch]
        data_5m = yf.download(btk, period="1mo", interval="5m", group_by="ticker", progress=False, threads=True)
        for sym in batch:
            tk = f"{sym}.NS"
            try:
                df = data_5m[tk] if len(batch) > 1 else data_5m
                df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                if df.empty:
                    continue
                if df.index.tz is None:
                    df.index = df.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
                else:
                    df.index = df.index.tz_convert("Asia/Kolkata")

                for day_str, day_df in df.groupby(df.index.strftime("%Y-%m-%d")):
                    prev_c = prev_close_map.get((sym, day_str))
                    if not prev_c or len(day_df) < 5:
                        continue
                    day_open = float(day_df.iloc[0]["Open"])
                    gap_pct = (day_open - prev_c) / prev_c * 100.0
                    if gap_pct > 4.0:
                        continue

                    run_low = float("inf")
                    run_high = 0.0
                    cum_turnover = 0.0
                    cum_vol = 0.0
                    triggered = None

                    for ts, bar in day_df.iterrows():
                        hm = (ts.hour, ts.minute)
                        b_hi = float(bar["High"])
                        b_lo = float(bar["Low"])
                        b_cl = float(bar["Close"])
                        b_vol = float(bar["Volume"])
                        run_low = min(run_low, b_lo)
                        run_high = max(run_high, b_hi)
                        cum_turnover += b_cl * b_vol
                        cum_vol += b_vol

                        if hm < (9, 15) or hm > (10, 30) or cum_vol <= 0:
                            continue
                        vwap = cum_turnover / cum_vol
                        dist_vwap_pct = (b_cl - vwap) / vwap * 100.0
                        dip_pct = (day_open - run_low) / day_open * 100.0
                        near_hi_pct = (run_high - b_cl) / run_high * 100.0 if run_high else 99.0
                        pct = (b_cl - prev_c) / prev_c * 100.0
                        t_cr = cum_turnover / 1e7
                        is_10_uc = (9.90 <= pct <= 10.05 and abs(run_high - b_cl) < 0.02)

                        if (dip_pct <= 0.35 and near_hi_pct <= 1.5 and 5.0 <= pct <= 13.0
                                and not is_10_uc
                                and MIN_TURNOVER_CR <= t_cr <= MAX_TURNOVER_CR
                                and MIN_VWAP_PCT <= dist_vwap_pct <= MAX_VWAP_PCT):
                            triggered = (ts, b_cl, pct, gap_pct, dip_pct, t_cr, vwap, dist_vwap_pct)
                            break

                    if not triggered:
                        continue

                    trig_ts, entry, entry_pct, gap_pct, dip_pct, t_cr, vwap, dist_vwap_pct = triggered
                    after = day_df[day_df.index > trig_ts]
                    after = after[after.index.map(lambda x: (x.hour, x.minute) <= (15, 15))]
                    if after.empty:
                        continue

                    sl_price = entry * (1.0 - SL_FROM_ENTRY_PCT / 100.0)
                    t1_price = entry * (1.0 + TARGET_1_PCT / 100.0)
                    t2_price = entry * (1.0 + TARGET_2_PCT / 100.0)

                    outcome = "EOD"
                    exit_price = float(after.iloc[-1]["Close"])
                    peak_after = float(after["High"].max())
                    trough_after = float(after["Low"].min())

                    for _, ab in after.iterrows():
                        if float(ab["Low"]) <= sl_price:
                            outcome = "SL_HIT"
                            exit_price = sl_price
                            break
                        if float(ab["High"]) >= t2_price:
                            outcome = "TARGET_5PCT"
                            exit_price = t2_price
                            break
                        if float(ab["High"]) >= t1_price and outcome == "EOD":
                            outcome = "TARGET_3PCT"
                            exit_price = t1_price

                    raw_candidates.append({
                        "date": day_str,
                        "time_ist": trig_ts.strftime("%H:%M"),
                        "symbol": sym,
                        "entry_price": round(entry, 2),
                        "vwap": round(vwap, 2),
                        "dist_vwap_pct": round(dist_vwap_pct, 2),
                        "entry_day_pct": round(entry_pct, 2),
                        "turnover_cr": round(t_cr, 2),
                        "gap_pct": round(gap_pct, 2),
                        "dip_pct": round(dip_pct, 2),
                        "peak_pct": round((peak_after - entry) / entry * 100.0, 2),
                        "max_dd_pct": round((trough_after - entry) / entry * 100.0, 2),
                        "eod_pct": round((float(after.iloc[-1]["Close"]) - entry) / entry * 100.0, 2),
                        "outcome": outcome,
                        "exit_pct": round((exit_price - entry) / entry * 100.0, 2),
                    })
            except Exception:
                continue

    raw_candidates.sort(key=lambda x: (x["date"], x["time_ist"], -x["turnover_cr"]))
    final_trades = []
    per_day = {}
    for c in raw_candidates:
        d = c["date"]
        if per_day.get(d, 0) >= MAX_ALERTS_PER_DAY:
            continue
        ok, f_sc, val_sc, prof_sc = check_ep_quality_value(c["symbol"])
        if not ok:
            continue
        c["ep_fund"] = f_sc
        c["ep_val"] = val_sc
        c["ep_prof"] = prof_sc
        final_trades.append(c)
        per_day[d] = per_day.get(d, 0) + 1

    out_csv = "backtest_30d_results.csv"
    if final_trades:
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(final_trades[0].keys()))
            w.writeheader()
            w.writerows(final_trades)

    n = len(final_trades)
    wins = sum(1 for t in final_trades if t["exit_pct"] > 0)
    t3 = sum(1 for t in final_trades if t["peak_pct"] >= 3.0)
    t5 = sum(1 for t in final_trades if t["peak_pct"] >= 5.0)
    sl = sum(1 for t in final_trades if t["outcome"] == "SL_HIT")
    avg_ret = sum(t["exit_pct"] for t in final_trades) / n if n else 0.0

    print(f"\n=== 30-DAY BACKTEST SUMMARY ({n} alerts across {len(per_day)} trading days) ===")
    print(f"Wins (exit > 0%): {wins}/{n} ({wins/n*100:.1f}%)" if n else "No trades matched.")
    if n:
        print(f"Hit +3% peak: {t3}/{n} ({t3/n*100:.1f}%) | Hit +5% peak: {t5}/{n} ({t5/n*100:.1f}%) | SL Hit: {sl}/{n}")
        print(f"Average trade return: {avg_ret:+.2f}%")
        print("\nDate       | Time  | Symbol      | Entry    | VWAP% | TurnCr | Peak%  | EOD%   | Outcome     | Exit%  | EP F/V")
        for t in final_trades:
            print(f"{t['date']} | {t['time_ist']} | {t['symbol']:11s} | ₹{t['entry_price']:7.2f} | {t['dist_vwap_pct']:+4.1f}% | {t['turnover_cr']:6.1f} | {t['peak_pct']:+5.2f}% | {t['eod_pct']:+5.2f}% | {t['outcome']:11s} | {t['exit_pct']:+5.2f}% | {t['ep_fund']}/{t['ep_val']}")
        print(f"\nSaved full table to {out_csv}")


if __name__ == "__main__":
    run_backtest()
