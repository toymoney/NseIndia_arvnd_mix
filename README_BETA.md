# All Securities gainers + NSE announcements + EquityPandit beta

## Install
Upload the contents of this folder into your existing repository, preserving the `.github/workflows/nse-alerts.yml` path. Replace nse_alerts.py and that workflow. Add gainer_beta.py, analyse_beta.py and test_gainer_beta.py. requirements.txt is unchanged. Keep the existing TELEGRAM_TOKEN and TELEGRAM_CHAT_ID secrets. No new credentials.

The scheduled morning job starts at 09:10 IST and scans gainers from 09:15 until 15:30. The evening order watcher remains 15:45–21:30. GitHub scheduled starts can be delayed. Manual test_mode=1 executes one real cycle and may send Telegram messages, including existing Arvind/order catch-up messages.

## Rules
1. Stock appears in the NSE All Securities gainers response (`allSec`). All rows returned in that group are evaluated, including NIFTY members if present. F&O/NIFTY fallback is forbidden. This is the NSE gainers table, not a scan of every listed equity.
2. All 14 displayed screenshot scores must exactly equal the screenshot values. Totals: fundamental 6.6/10, technical 7.4/10. Fundamental pillars: profitability 1.9, valuation 0.3, leverage/liquidity 1.4, growth 1.0, earnings quality 0.6, efficiency/safety 1.5. Technical pillars: trend 2.0, momentum 1.4, volatility 0.4, volume 1.2, breakout 1.4, regime 1.1. Pillars compare rounded display values; raw precision is retained. Edit THRESHOLDS in gainer_beta.py if needed.
3. Exact same symbol has an announcement dated today in IST in the NSE equity announcements table. Any subject counts, including board meetings, general updates and contract wins. This does not assess whether the news is positive. Previous-day filings do not pass this rule.

Alert categories:
- ALL 3 RULES PASSED (EP BETA).
- RULES 1 + 3 PASSED — EP BETA: EP scores differ from the exact required values, unavailable, missing, or unresolved identity. Message distinguishes status.

At most one message per stock per category per IST day. A stock can first receive 1+3 and later upgrade to all-three. Successful sends persist in daily state; failed sends retry. A rare interruption after Telegram accepts but before saving state can duplicate a message. No hard total alert quota; limiting comes from filings + daily deduplication. No standalone gainer lists/new-entry messages or old combined bumper messages bypass these new rules. The standalone Arvind news and winning-project functions and their content are unchanged.

## Recording and timing
NSE cycle has the existing 60-second pause plus fetch/processing time. EP requests run with four workers and a five-minute cache per stock; a newly observed symbol is fetched immediately in that cycle. This is polling, not tick streaming or a guaranteed 60-second alert latency.

Every returned gainer is recorded before enrichment, even if it fails the filing check. Once seen, the stock remains tracked for the session, including when it leaves the gainers table; quote-equity supplies subsequent sampled prices. EP raw responses include all scores, descriptions, underlying fundamental/technical parameters, source calculatedAt/updatedAt, and observation timestamps. Cached snapshots retain their original observation time. Missing data is explicitly recorded and never treated as a pass. Source timestamps are stored verbatim; their timezone semantics and real intraday refresh cadence are not assumed.

Download `gainer-beta-research-...` from the GitHub run's Artifacts after each run. It contains:
- research/YYYY-MM-DD/cycles.jsonl: complete raw gainers and matched same-day announcements per cycle.
- observations.jsonl: stock observations, prices, all available EP parameters, timestamps, category and announcements.
- state.json: tracked symbols and alert deduplication.
- delivery.jsonl: failed Telegram sends, when any occur.

Workflow uploads records even on ordinary failures; daily cache carries records and dedup state across sequential runs. Hard cancellation/runner loss can prevent final saving. Artifacts retain for 30 days. Keep downloaded daily recordings for multi-session analysis.

Run `python analyse_beta.py research/YYYY-MM-DD` on downloaded/extracted records to export beta_review.csv. The CSV contains observed prices and displayed scores; JSONL retains every raw parameter for deeper analysis. No retrospective target-hit or accuracy claims are fabricated from sparse samples. Upload several days of research artifacts for comparison of score changes versus later sampled price movements.

## Verification
Seven offline tests cover strict universe selection, thresholds, missing data, displayed rounding, same-day filings, no-filing exclusion, repeat suppression, category upgrade, continuous recording and failed-delivery retry. Live EquityPandit Marsons search and ratings endpoint were checked and all 14 screenshot values matched. NSE returned HTTP 503 from this environment, so live NSE matching and end-to-end Telegram delivery remain to be verified in your GitHub run. No Telegram messages were sent during development.
