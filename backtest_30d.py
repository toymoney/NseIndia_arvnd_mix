"""
Full-NSE 30-Day Intraday Backtest (EP-free Price + VWAP + RVOL Breakout, 1 morning + 1 afternoon/day).
Scans NSE EQUITY_L.csv (~2,000 EQ stocks, excluding Nifty 50 large-caps).
"""
import csv
import io
import requests
import pandas as pd
import yfinance as yf

MAX_MORNING_ALERTS = 1
MAX_AFTERNOON_ALERTS = 1
MIN_TURNOVER_CR = 3.0
MIN_RVOL = 3.0            # at least 3x 10-day average daily volume
MIN_VWAP_PCT = 1.2
MAX_VWAP_PCT = 3.0
TARGET_1_PCT = 5.0
TARGET_2_PCT = 8.0
SL_FROM_ENTRY_PCT = 2.5   # -2.5% SL for small-cap volatility


def get_full_nse_universe():
    """Fetch full NSE EQ list (~2,000 stocks) and exclude Nifty 50 large-caps."""
    headers = {"User-Agent": "Mozilla/5.0"}
    nifty50 = set()
    try:
        r50 = requests.get("https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv", headers=headers, timeout=15)
        if r50.status_code == 200 and "Symbol" in r50.text:
            nifty50 = set(pd.read_csv(io.StringIO(r50.text))["Symbol"].dropna().astype(str).str.strip())
    except Exception:
        pass

    syms = set()
    try:
        r = requests.get("https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv", headers=headers, timeout=20)
        if r.status_code == 200 and "SYMBOL" in r.text:
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip() for c in df.columns]
            if "SERIES" in df.columns:
                df = df[df["SERIES"].astype(str).str.strip() == "EQ"]
            syms.update(df["SYMBOL"].dropna().astype(str).str.strip())
    except Exception as e:
        print(f"EQUITY_L.csv warning: {e}")

    if len(syms) < 300:
        for u in (
            "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
            "https://www.niftyindices.com/IndexConstituent/ind_niftysmallcap250list.csv",
            "https://www.niftyindices.com/IndexConstituent/ind_niftymicrocap250_list.csv",
        ):
            try:
                r = requests.get(u, headers=headers, timeout=15)
                if r.status_code == 200 and "Symbol" in r.text:
                    syms.update(pd.read_csv(io.StringIO(r.text))["Symbol"].dropna().astype(str).str.strip())
            except Exception:
                pass

    syms.update(["SAKSOFT", "SOLEX", "NDLVENTURE", "CARRARO", "TRIVENI", "IVALUE", "OLAELEC", "MOL", "STUDDS"])
    syms = sorted(s for s in syms if s and s.isalnum() and s not in nifty50)
    print(f"Loaded {len(syms)} NSE non-Nifty50 EQ symbols.")
    return syms


def run_backtest():
    syms = get_full_nse_universe()

    # Step 1: Fast daily pre-filter in batches of 200 to find stocks with >= +6% spike & >= 3 Cr turnover
    print("Pre-filtering full NSE universe on 2-month daily bars...")
    active_syms = []
    prev_close_map = {}
    avg_vol_map = {}

    for i in range(0, len(syms), 200):
        batch = syms[i:i + 200]
        tickers = [f"{s}.NS" for s in batch]
        try:
            daily = yf.download(tickers, period="2mo", interval="1d", group_by="ticker", progress=False, threads=True)
        except Exception:
            continue
        for sym in batch:
            tk = f"{sym}.NS"
            try:
                df = daily[tk] if len(batch) > 1 else daily
                df = df.dropna(subset=["Open", "High", "Close", "Volume"])
                if len(df) < 12:
                    continue
                df = df.copy()
                df["prev_close"] = df["Close"].shift(1)
                df["avg_vol_10"] = df["Volume"].shift(1).rolling(10).mean()
                recent = df.tail(22)
                hit = False
                for idx, row in recent.iterrows():
                    dstr = idx.strftime("%Y-%m-%d")
                    pc = row["prev_close"]
                    av = row["avg_vol_10"]
                    if pd.notna(pc) and pc > 0:
                        prev_close_map[(sym, dstr)] = float(pc)
                    if pd.notna(av) and av > 0:
                        avg_vol_map[(sym, dstr)] = float(av)
                    if pd.notna(pc) and pc > 0:
                        hi_pct = (float(row["High"]) - float(pc)) / float(pc) * 100.0
                        day_t_cr = float(row["Close"]) * float(row["Volume"]) / 1e7
                        if hi_pct >= 6.0 and day_t_cr >= MIN_TURNOVER_CR:
                            hit = True
                if hit:
                    active_syms.append(sym)
            except Exception:
                continue

    print(f"Pre-filtered to {len(active_syms)} active small/mid-cap movers. Downloading 5-min bars...")
    raw_candidates = []

    for i in range(0, len(active_syms), 50):
        batch = active_syms[i:i + 50]
        btk = [f"{s}.NS" for s in batch]
        try:
            data_5m = yf.download(btk, period="1mo", interval="5m", group_by="ticker", progress=False, threads=True)
        except Exception:
            continue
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
                    avg_v = avg_vol_map.get((sym, day_str))
                    if not prev_c or not avg_v or len(day_df) < 5:
                        continue
                    day_open = float(day_df.iloc[0]["Open"])
                    gap_pct = (day_open - prev_c) / prev_c * 100.0
                    if gap_pct > 3.0:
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

                        if hm < (9, 15) or hm > (14, 45) or cum_vol <= 0:
                            continue
                        vwap = cum_turnover / cum_vol
                        dist_vwap_pct = (b_cl - vwap) / vwap * 100.0
                        dip_pct = (day_open - run_low) / day_open * 100.0
                        near_hi_pct = (run_high - b_cl) / run_high * 100.0 if run_high else 99.0
                        pct = (b_cl - prev_c) / prev_c * 100.0
                        t_cr = cum_turnover / 1e7
                        rvol = cum_vol / avg_v
                        is_10_uc = (9.90 <= pct <= 10.05 and abs(run_high - b_cl) < 0.02)

                        if (dip_pct <= 1.2 and near_hi_pct <= 1.5 and 5.0 <= pct <= 12.0
                                and not is_10_uc
                                and t_cr >= MIN_TURNOVER_CR
                                and rvol >= MIN_RVOL
                                and MIN_VWAP_PCT <= dist_vwap_pct <= MAX_VWAP_PCT):
                            slot = "MORNING" if hm < (11, 30) else "AFTERNOON"
                            triggered = (ts, slot, b_cl, pct, gap_pct, dip_pct, t_cr, vwap, dist_vwap_pct, rvol)
                            break

                    if not triggered:
                        continue

                    trig_ts, slot, entry, entry_pct, gap_pct, dip_pct, t_cr, vwap, dist_vwap_pct, rvol = triggered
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
                            outcome = "TARGET_8PCT"
                            exit_price = t2_price
                            break
                        if float(ab["High"]) >= t1_price and outcome == "EOD":
                            outcome = "TARGET_5PCT"
                            exit_price = t1_price

                    raw_candidates.append({
                        "date": day_str,
                        "time_ist": trig_ts.strftime("%H:%M"),
                        "slot": slot,
                        "symbol": sym,
                        "entry_price": round(entry, 2),
                        "vwap": round(vwap, 2),
                        "dist_vwap_pct": round(dist_vwap_pct, 2),
                        "rvol": round(rvol, 1),
                        "entry_day_pct": round(entry_pct, 2),
                        "turnover_cr": round(t_cr, 2),
                        "peak_pct": round((peak_after - entry) / entry * 100.0, 2),
                        "max_dd_pct": round((trough_after - entry) / entry * 100.0, 2),
                        "eod_pct": round((float(after.iloc[-1]["Close"]) - entry) / entry * 100.0, 2),
                        "outcome": outcome,
                        "exit_pct": round((exit_price - entry) / entry * 100.0, 2),
                    })
            except Exception:
                continue

    # Pick earliest trigger per slot (highest RVOL breaks ties), max 1 morning + 1 afternoon/day
    raw_candidates.sort(key=lambda x: (x["date"], x["time_ist"], -x["rvol"]))
    final_trades = []
    slot_counts = {}
    for c in raw_candidates:
        key = (c["date"], c["slot"])
        cap = MAX_MORNING_ALERTS if c["slot"] == "MORNING" else MAX_AFTERNOON_ALERTS
        if slot_counts.get(key, 0) >= cap:
            continue
        final_trades.append(c)
        slot_counts[key] = slot_counts.get(key, 0) + 1

    out_csv = "backtest_30d_results.csv"
    if final_trades:
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(final_trades[0].keys()))
            w.writeheader()
            w.writerows(final_trades)

    n = len(final_trades)
    days = len(set(t["date"] for t in final_trades))
    wins = sum(1 for t in final_trades if t["exit_pct"] > 0)
    t5 = sum(1 for t in final_trades if t["peak_pct"] >= 5.0)
    t8 = sum(1 for t in final_trades if t["peak_pct"] >= 8.0)
    sl = sum(1 for t in final_trades if t["outcome"] == "SL_HIT")
    avg_ret = sum(t["exit_pct"] for t in final_trades) / n if n else 0.0
    tot_ret = sum(t["exit_pct"] for t in final_trades)
    gw = sum(t["exit_pct"] for t in final_trades if t["exit_pct"] > 0)
    gl = abs(sum(t["exit_pct"] for t in final_trades if t["exit_pct"] < 0))
    pf = gw / gl if gl > 0 else float("inf")

    print(f"\n=== FULL-NSE 30-DAY BACKTEST ({n} trades across {days} trading days) ===")
    if n:
        print(f"Wins (exit > 0%): {wins}/{n} ({wins/n*100:.1f}%) | +5% peak: {t5}/{n} ({t5/n*100:.0f}%) | +8% peak: {t8}/{n} | SL Hit: {sl}/{n}")
        print(f"Avg Exit: {avg_ret:+.2f}% | Total Return: {tot_ret:+.2f}% | Profit Factor: {pf:.2f}")
        print("\nDate       | Time  | Slot      | Symbol      | Entry    | RVOL  | VWAP% | Peak%  | EOD%   | Outcome     | Exit%")
        for t in final_trades:
            print(f"{t['date']} | {t['time_ist']} | {t['slot']:9s} | {t['symbol']:11s} | ₹{t['entry_price']:7.2f} | {t['rvol']:4.1f}x | {t['dist_vwap_pct']:+4.1f}% | {t['peak_pct']:+5.2f}% | {t['eod_pct']:+5.2f}% | {t['outcome']:11s} | {t['exit_pct']:+5.2f}%")
        print(f"\nSaved full table to {out_csv}")


if __name__ == "__main__":
    run_backtest()
