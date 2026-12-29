"""Publishes recent NSE order-win filings for the Kotak order-short bot (toymoney/Nifty-Algo-S3).

Writes orders_queue.json (filings since the last 15:30 close) to the 'orders-queue' branch,
which the bot reads as a backup when NSE blocks its server.
"""
import datetime as dt
import json
import os

os.environ.setdefault("TELEGRAM_TOKEN", "")
os.environ.setdefault("TELEGRAM_CHAT_ID", "")

import backtest_orders as B  # noqa: E402
import nse_alerts as N  # noqa: E402

since = N.last_close() - dt.timedelta(days=1)          # a little extra; the bot applies the exact window
df = B.fetch_filings(5)
rows = []
if not df.empty:
    for _, r in df.iterrows():
        if r.filed >= since:
            rows.append({"symbol": r.symbol, "filed": r.filed.strftime("%d-%b-%Y %H:%M:%S")})
out = {"generated": dt.datetime.now(B.IST).isoformat(timespec="seconds"), "filings": rows}
with open("orders_queue.json", "w") as f:
    json.dump(out, f, indent=1)
print(f"{len(rows)} order filings since {since:%d-%b %H:%M}")
