"""All-Securities Mid/Small-Cap Sniper: EP Quality/Value ON + NSE filings since prev close + Chartink 9:25-9:45 AM cross-match + full CSV logging."""
import csv
import datetime as dt
import html as html_lib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote
import requests

ROOT = Path(os.getenv('RESEARCH_DIR', 'research'))
MAX_MORNING_ALERTS = int(os.getenv('MAX_MORNING_ALERTS', '1'))     # 09:20 - 11:30 IST
MAX_AFTERNOON_ALERTS = int(os.getenv('MAX_AFTERNOON_ALERTS', '1')) # 11:30 - 14:45 IST
MIN_TURNOVER_CR = float(os.getenv('MIN_TURNOVER_CR', '3.0'))
MAX_TURNOVER_CR = float(os.getenv('MAX_TURNOVER_CR', '15.0'))      # exclude heavy large-cap turnover
MAX_MCAP_CR = float(os.getenv('MAX_MCAP_CR', '20000.0'))           # mid & small cap only
MIN_VWAP_PCT = float(os.getenv('MIN_VWAP_PCT', '1.0'))             # sweet spot: +1.0% to +3.0% above VWAP
MAX_VWAP_PCT = float(os.getenv('MAX_VWAP_PCT', '3.0'))

CHARTINK_URL = os.getenv(
    'CHARTINK_URL',
    'https://chartink.com/screener/copy-rajesh-intraday-buying-seen-in-the-past-15-minutes-3',
)
CHARTINK_FETCH_START = (9, 28)  # capture 9:25 AM Chartink list once (with ~3 min free-tier delay)
CHARTINK_FETCH_END = (9, 33)    # never re-fetch Chartink after this
CHARTINK_MATCH_END = (14, 45)   # match live NSE Top-20 against the FROZEN 9:25 AM list all day until 14:45 IST

THRESHOLDS = {
    'Fundamental Rating Breakdown': 6.6, 'Profitability': 1.9,
    'Valuation': .3, 'Leverage & Liquidity': 1.4, 'Growth': 1.,
    'Earnings Quality': .6, 'Efficiency & Safety': 1.5,
    'Technical Rating Breakdown': 7.4, 'Trend Structure': 2.,
    'Momentum': 1.4, 'Volatility Profile': .4, 'Volume Confirmation': 1.2,
    'Breakout Positioning': 1.4, 'Regime Check': 1.1,
}
PILLARS = list(THRESHOLDS.keys())
_cache = {}
_codes = {}
API = 'https://uapi.equitypandit.com/serve/api/v1/market-scans/stocks'


def all_security_rows(payload):
    group = payload.get('allSec')
    if not isinstance(group, dict) or not isinstance(group.get('data'), list):
        raise ValueError('NSE All Securities (allSec) missing; refusing index fallback')
    return [r for r in group['data'] if r.get('symbol')]


def parse_scaled_num(s):
    if not s:
        return 0.0
    s = str(s).replace(',', '').strip()
    try:
        if s.endswith('Cr'):
            return float(s[:-2].strip()) * 1e7
        if s.endswith('L'):
            return float(s[:-1].strip()) * 1e5
        if s.endswith('K'):
            return float(s[:-1].strip()) * 1e3
        return float(s)
    except Exception:
        return 0.0


def parse_turnover_cr(s):
    return parse_scaled_num(s) / 1e7


def parse_ratings(payload, symbol):
    data = payload.get('data') or {}
    if str(data.get('symbol', '')).upper() != symbol.upper():
        return {'status': 'identity_unverified', 'values': {}, 'passed': False}
    values = {}
    for section in ('fundamental', 'technical'):
        part = data.get(section) or {}
        title = section.title() + ' Rating Breakdown'
        if part.get('rating') is not None:
            values[title] = {'score': round(float(part['rating']), 2), 'maximum': 10}
        for item in (part.get('breakdown') or {}).get('pillars', []):
            if item.get('score') is not None and item.get('max') is not None:
                values[item['label']] = {
                    'score': float(format(float(item['score']), '.1f')),
                    'raw_score': item['score'],
                    'maximum': float(item['max']),
                }
    complete = all(k in values for k in THRESHOLDS)
    f_score = (values.get('Fundamental Rating Breakdown') or {}).get('score')
    val_score = (values.get('Valuation') or {}).get('score')
    prof_score = (values.get('Profitability') or {}).get('score')
    passed = bool(
        f_score is not None and val_score is not None and (
            (f_score >= 6.0 and val_score >= 1.5)
            or (f_score >= 7.5 and (prof_score or 0) >= 1.8 and val_score >= 1.4)
        )
    )
    return {
        'status': 'ok' if complete else 'ratings_missing',
        'values': values,
        'passed': passed,
        'source_updated_at': data.get('updatedAt'),
        'source_calculated_at': data.get('calculatedAt'),
    }


def ep_snapshot(symbol, name, timestamp):
    cached = _cache.get(symbol)
    if cached and time.monotonic() - cached[0] < 300:
        return {**cached[1], 'cached': True}
    result = {'observed_at': timestamp, 'cached': False, 'status': 'unavailable', 'passed': False, 'values': {}}
    try:
        if symbol not in _codes:
            r = requests.get(API, params={'search': symbol}, timeout=12)
            r.raise_for_status()
            matches = (r.json().get('data') or {}).get('dataList', [])
            matches = [x for x in matches if str(x.get('symbol', '')).upper() == symbol.upper()]
            if len(matches) != 1:
                raise ValueError('No unique exact symbol match')
            _codes[symbol] = matches[0]['coCode']
            result['mcap_cr'] = matches[0].get('mcap') or matches[0].get('marketCap')
            result['cap_type'] = str(matches[0].get('capType') or matches[0].get('marketCapCategory') or '')
        r = requests.get(API + '/' + str(_codes[symbol]) + '/ratings', timeout=12)
        r.raise_for_status()
        result.update(parse_ratings(r.json(), symbol))
        result['url'] = 'https://www.equitypandit.com/share-price/' + quote(symbol.lower(), safe='')
    except Exception as exc:
        result['error'] = type(exc).__name__
    _cache[symbol] = (time.monotonic(), result)
    return result


# ---------- Chartink screener fetch (HTTP + shared Playwright fallback) ----------
def fetch_chartink_stocks(url=CHARTINK_URL, pw_fetcher=None):
    """Return list of dicts [{'nsecode': ..., 'close': ..., 'per_chg': ..., 'volume': ...}] from Chartink."""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Accept-Language': 'en-IN,en;q=0.9',
    }
    # Method 1: Fast HTTP CSRF + scan_clause extraction
    try:
        s = requests.Session()
        r = s.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        page_html = r.text
        m_csrf = re.search(r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', page_html)
        csrf = m_csrf.group(1) if m_csrf else None

        clause = os.getenv('CHARTINK_SCAN_CLAUSE', '').strip()
        if not clause:
            for pat in (
                r'scan_clause["\']?\s*[:=]\s*["\'](\([^"\']+?\))["\']',
                r':scan-clause=["\']([^"\']+)["\']',
                r'&quot;scan_clause&quot;:&quot;([^&]+?)&quot;',
            ):
                mc = re.search(pat, page_html)
                if mc:
                    clause = html_lib.unescape(mc.group(1)).replace('\\/', '/')
                    break

        if csrf and clause:
            pr = s.post(
                'https://chartink.com/screener/process',
                headers={
                    **headers,
                    'X-CSRF-TOKEN': csrf,
                    'X-Requested-With': 'XMLHttpRequest',
                    'Referer': url,
                },
                data={'scan_clause': clause},
                timeout=15,
            )
            if pr.status_code == 200:
                rows = (pr.json() or {}).get('data')
                if isinstance(rows, list):
                    return rows
    except Exception as exc:
        print('chartink HTTP fetch warning:', type(exc).__name__, exc, flush=True)

    # Method 2: Shared Playwright browser fallback (intercepts live /screener/process JSON)
    if pw_fetcher is not None:
        try:
            rows = pw_fetcher(url)
            if isinstance(rows, list):
                return rows
        except Exception as exc:
            print('chartink Playwright fallback warning:', type(exc).__name__, exc, flush=True)

    return []



_vol3m_cache = {}


def check_3m_vol_pattern(symbol, day_str):
    """
    Check 09:15 (C1), 09:18 (C2), 09:21 (C3) 3-min opening candle volume pattern via yfinance.
    Returns dict: {ok, exact_c123, c1_vol, c2_vol, c3_vol, c1_pct, note}
    Pattern: C1 modest (<=3% gain) + C2 < C1 (quiet pause) + C3 (or C4-C5) > C1 (volume surge).
    """
    key = (symbol.upper(), day_str)
    if key in _vol3m_cache:
        return _vol3m_cache[key]
    res = {'ok': False, 'exact_c123': False, 'c1_vol': '', 'c2_vol': '', 'c3_vol': '', 'c1_pct': '', 'note': 'unavailable'}
    try:
        import yfinance as yf
        df = yf.download(f'{symbol.upper()}.NS', period='2d', interval='1m', progress=False, auto_adjust=False)
        if df is None or df.empty:
            _vol3m_cache[key] = res
            return res
        if hasattr(df.columns, 'levels'):
            df.columns = df.columns.get_level_values(0)
        if df.index.tz is None:
            df.index = df.index.tz_localize('UTC').tz_convert('Asia/Kolkata')
        else:
            df.index = df.index.tz_convert('Asia/Kolkata')
        today_df = df[df.index.strftime('%Y-%m-%d') == day_str]
        if len(today_df) < 9:
            _vol3m_cache[key] = res
            return res
        bars3 = today_df.resample('3min', origin='start_day', offset='15min').agg({
            'Open': 'first', 'High': 'max', 'Low': 'min', 'Close': 'last', 'Volume': 'sum'
        }).dropna()
        bars3 = bars3[(bars3.index.hour == 9) & (bars3.index.minute >= 15)]
        if len(bars3) < 3:
            _vol3m_cache[key] = res
            return res
        c1, c2, c3 = bars3.iloc[0], bars3.iloc[1], bars3.iloc[2]
        v1, v2, v3 = float(c1['Volume']), float(c2['Volume']), float(c3['Volume'])
        c1_op, c1_cl = float(c1['Open']), float(c1['Close'])
        c1_pct = round((c1_cl - c1_op) / c1_op * 100.0, 2) if c1_op > 0 else 0.0
        max_v35 = max(float(bars3.iloc[i]['Volume']) for i in range(2, min(5, len(bars3))))
        exact_c123 = (v1 > 0 and v2 < v1 and v3 > v1)
        dip_surge = (v1 > 0 and v2 < v1 and max_v35 > v1)
        not_blowoff = (c1_pct <= 3.0)
        ok = bool(dip_surge and not_blowoff)
        note = 'exact C1>C2 & C3>C1' if (exact_c123 and not_blowoff) else (
            'dip+surge (C2<C1, C3-5>C1)' if ok else (
                f'C1 blowoff ({c1_pct:+}%)' if not not_blowoff else 'no C1>C2<C3 surge'
            )
        )
        res = {
            'ok': ok,
            'exact_c123': exact_c123,
            'c1_vol': int(v1),
            'c2_vol': int(v2),
            'c3_vol': int(v3),
            'c1_pct': c1_pct,
            'note': note,
        }
    except Exception as exc:
        res['note'] = f'err:{type(exc).__name__}'
    _vol3m_cache[key] = res
    return res

def compute_vwap_info(row):
    val = parse_scaled_num(row.get('turnover'))
    qty = parse_scaled_num(row.get('trade_quantity'))
    try:
        ltp = float(row['ltp'])
    except (KeyError, TypeError, ValueError):
        return None, None
    if val <= 0 or qty <= 0:
        return None, None
    vwap = val / qty
    dist_pct = (ltp - vwap) / vwap * 100.0
    return round(vwap, 2), round(dist_pct, 2)


def evaluate_sniper(row, ep, ref_now, force=False, polls_top20=1, prev_ltp=None):
    """Mid/Small-Cap + EquityPandit Quality/Value ON + Open≈Low + VWAP (+1% to +3%)."""
    hm_now = (ref_now.hour, ref_now.minute)
    if not force and not ((9, 20) <= hm_now <= (14, 45)):
        return False, None, {}
    slot = 'MORNING' if hm_now < (11, 30) else 'AFTERNOON'
    try:
        op = float(row['open_price'])
        lo = float(row['low_price'])
        hi = float(row['high_price'])
        ltp = float(row['ltp'])
        prev = float(row['prev_price'])
        pct = float(row['perChange'])
    except (KeyError, TypeError, ValueError):
        return False, slot, {}
    if op <= 0 or hi <= 0 or prev <= 0:
        return False, slot, {}

    t_cr = parse_turnover_cr(row.get('turnover'))
    gap_pct = (op - prev) / prev * 100.0
    dip_pct = (op - lo) / op * 100.0
    near_hi_pct = (hi - ltp) / hi * 100.0
    vwap, dist_vwap_pct = compute_vwap_info(row)
    is_10_uc = (9.90 <= pct <= 10.05 and abs(hi - ltp) < 0.02)

    mcap_val = ep.get('mcap_cr')
    try:
        mcap_ok = (mcap_val is None or float(mcap_val) <= MAX_MCAP_CR)
    except (TypeError, ValueError):
        mcap_ok = True
    not_large = ('large' not in str(ep.get('cap_type') or '').lower()) and mcap_ok

    metrics = {
        't_cr': round(t_cr, 2),
        'gap_pct': round(gap_pct, 2),
        'dip_pct': round(dip_pct, 2),
        'near_hi_pct': round(near_hi_pct, 2),
        'vwap': vwap,
        'dist_vwap_pct': dist_vwap_pct,
    }
    confirmed = force or (polls_top20 >= 2 and prev_ltp is not None and ltp >= float(prev_ltp))
    ok = (
        confirmed
        and gap_pct <= 3.0
        and dip_pct <= 0.9
        and ltp >= 20.0
        and near_hi_pct <= 1.0
        and 5.0 <= pct <= 9.0
        and not is_10_uc
        and MIN_TURNOVER_CR <= t_cr <= MAX_TURNOVER_CR
        and dist_vwap_pct is not None
        and MIN_VWAP_PCT <= dist_vwap_pct <= MAX_VWAP_PCT
        and not_large
        and bool(ep.get('passed'))
    )
    return ok, slot, metrics


def append(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def save_state(path, state):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state), encoding='utf-8')
    tmp.replace(path)


def prev_market_close(ref_now):
    """Previous trading day's 15:30 IST (captures all evening/overnight/weekend NSE filings)."""
    d = ref_now.replace(hour=15, minute=30, second=0, microsecond=0) - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def filings_since_close(data, cutoff):
    if isinstance(data, dict):
        data = data.get('data')
    if not isinstance(data, list):
        raise ValueError('Invalid announcement response')
    out = {}
    tz = cutoff.tzinfo
    for x in data:
        try:
            stamp = dt.datetime.strptime(x.get('an_dt', ''), '%d-%b-%Y %H:%M:%S')
            if tz is not None:
                stamp = stamp.replace(tzinfo=tz)
        except ValueError:
            continue
        if stamp > cutoff:
            out.setdefault(str(x.get('symbol', '')).upper(), []).append(x)
    return out


def telegram(text):
    r = requests.post(
        'https://api.telegram.org/bot' + os.environ['TELEGRAM_TOKEN'] + '/sendMessage',
        json={'chat_id': os.environ['TELEGRAM_CHAT_ID'], 'text': text[:4000]},
        timeout=15,
    )
    r.raise_for_status()
    if not r.json().get('ok'):
        raise RuntimeError('Telegram did not accept message')


def _write_summary_csv(folder, state):
    """Write complete ~15 KB daily summary.csv recording all metrics, Chartink match, filings, and 14 EP scores."""
    sent_map = {s.split(':')[0]: s.split(':')[1] for s in state.get('sent', [])}
    summary = state.get('summary') or {}
    if not summary:
        return
    fieldnames = [
        'symbol', 'alerted', 'in_chartink', 'chartink_time', 'vol3m_ok', 'vol_c1', 'vol_c2', 'vol_c3', 'c1_pct',
        'first_seen', 'last_seen_top20', 'polls_top20',
        'entry_ltp', 'entry_day_pct', 'gap_pct', 'dip_pct', 'entry_vwap', 'dist_vwap_pct',
        'peak_ltp', 'day_high', 'last_ltp',
        'gain_to_peak_pct', 'gain_to_last_pct', 'max_dd_pct',
        'turnover_at_entry', 'dist_52w_high_pct', 'mcap_cr', 'cap_type',
        'has_filing', 'filing_dt', 'filing_desc', 'ep_status', 'ep_passed', 'ge14_passed', *PILLARS,
    ]
    out_path = folder / 'summary.csv'
    tmp_path = out_path.with_suffix('.tmp')
    with tmp_path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for sym in sorted(summary):
            s = summary[sym]
            entry = float(s['entry_ltp'])
            peak = float(s['peak_ltp'])
            last = float(s['last_ltp'])
            trough = float(s['min_ltp'])
            ep_vals = s.get('ep_vals') or {}
            row = {
                'symbol': sym,
                'alerted': sent_map.get(sym, ''),
                'in_chartink': 1 if s.get('in_chartink') else 0,
                'chartink_time': s.get('chartink_time', ''),
                'vol3m_ok': 1 if s.get('vol3m_ok') else 0,
                'vol_c1': s.get('vol_c1', ''),
                'vol_c2': s.get('vol_c2', ''),
                'vol_c3': s.get('vol_c3', ''),
                'c1_pct': s.get('c1_pct', ''),
                'first_seen': s['first_seen'],
                'last_seen_top20': s['last_seen_top20'],
                'polls_top20': s['polls_top20'],
                'entry_ltp': entry,
                'entry_day_pct': s.get('entry_day_pct', ''),
                'gap_pct': s.get('gap_pct', ''),
                'dip_pct': s.get('dip_pct', ''),
                'entry_vwap': s.get('entry_vwap', ''),
                'dist_vwap_pct': s.get('dist_vwap_pct', ''),
                'peak_ltp': peak,
                'day_high': s.get('day_high', peak),
                'last_ltp': last,
                'gain_to_peak_pct': round((peak - entry) / entry * 100, 2) if entry else '',
                'gain_to_last_pct': round((last - entry) / entry * 100, 2) if entry else '',
                'max_dd_pct': round((trough - entry) / entry * 100, 2) if entry else '',
                'turnover_at_entry': s.get('turnover_at_entry', ''),
                'dist_52w_high_pct': s.get('dist_52w_high_pct', ''),
                'mcap_cr': s.get('mcap_cr', ''),
                'cap_type': s.get('cap_type', ''),
                'has_filing': 1 if s.get('filing_dt') else 0,
                'filing_dt': s.get('filing_dt', ''),
                'filing_desc': s.get('filing_desc', ''),
                'ep_status': s.get('ep_status', ''),
                'ep_passed': 1 if s.get('ep_passed') else 0,
                'ge14_passed': sum(1 for k, v in THRESHOLDS.items() if ep_vals.get(k) is not None and ep_vals[k] >= v),
            }
            for k in PILLARS:
                row[k] = ep_vals.get(k, '')
            w.writerow(row)
    tmp_path.replace(out_path)


def _check_chartink_matches(ref_now, state, current, snapshots, filings, folder, force=False, pw_fetcher=None):
    """Freeze the 9:25 AM Chartink list ONCE (09:28-09:33), then match against live NSE Top-20 until 09:45 IST."""
    hm_now = (ref_now.hour, ref_now.minute)
    if not force and not (CHARTINK_FETCH_START <= hm_now <= CHARTINK_MATCH_END):
        return

    # Step 1: Fetch & freeze the 9:25 AM Chartink list ONCE (never re-fetch Chartink after)
    if not state.get('chartink_925_frozen'):
        if not force and hm_now > CHARTINK_FETCH_END:
            return
        ci_rows = fetch_chartink_stocks(CHARTINK_URL, pw_fetcher=pw_fetcher)
        if not ci_rows:
            return
        frozen = sorted({
            str(x.get('nsecode') or x.get('symbol') or '').strip().upper()
            for x in ci_rows
            if str(x.get('nsecode') or x.get('symbol') or '').strip()
        })
        if not frozen:
            return
        state['chartink_925_list'] = frozen
        state['chartink_925_frozen'] = True
        state['chartink_captured_at'] = ref_now.strftime('%H:%M:%S')

    # Step 2: Match live NSE Top-20 gainers ONLY against the frozen 9:25 AM list until 09:45 IST
    ci_syms = {s: True for s in state.get('chartink_925_list', [])}
    if not ci_syms:
        return

    state.setdefault('chartink_alerted', [])
    tracked_upper = {k.upper(): k for k in state['tracked']}
    matched_all = [tracked_upper[s] for s in ci_syms if s in tracked_upper]
    new_matches = [sym for sym in matched_all if sym not in state['chartink_alerted']]

    # Mark in summary.csv for analysis
    t_str = ref_now.strftime('%H:%M:%S')
    for sym in matched_all:
        if sym in state['summary']:
            state['summary'][sym]['in_chartink'] = True
            if not state['summary'][sym].get('chartink_time'):
                state['summary'][sym]['chartink_time'] = t_str

    if not new_matches:
        return

    # Filter out large-caps from the alert list if EP metadata confirms Large Cap
    lines = [
        f"🔍 CHARTINK 9:25 AM MATCH ({ref_now:%d-%b %H:%M:%S} IST)",
        f"Chartink stocks: {len(ci_syms)} | Matched NSE Top-20 Gainers: {len(new_matches)}",
        "",
    ]
    alerted_now = []
    for sym in new_matches:
        row = current.get(sym) or (state['tracked'].get(sym) or {}).get('first_row') or {}
        ep = snapshots.get(sym) or {}
        s_rec = state['summary'].get(sym) or {}
        cap_type = str(ep.get('cap_type') or s_rec.get('cap_type') or '').lower()
        if 'large' in cap_type:
            continue
        if not force:
            try:
                ci_ltp = float(row.get('ltp', 0))
                ci_hi = float(row.get('high_price', 0))
                ci_pct = float(row.get('perChange', 99))
                ci_tcr = parse_turnover_cr(row.get('turnover'))
                ci_nhi = (ci_hi - ci_ltp) / ci_hi * 100.0 if ci_hi > 0 else 99.0
                ci_polls = int(s_rec.get('polls_top20', 0))
                ci_prev = s_rec.get('prev_ltp')
                if not (
                    sym in current
                    and ci_polls >= 2
                    and ci_prev is not None and ci_ltp >= float(ci_prev)
                    and ci_ltp >= 20.0
                    and ci_pct <= 9.0
                    and ci_nhi <= 1.0
                    and ci_tcr <= 25.0
                ):
                    continue
            except Exception:
                continue
        vals = ep.get('values') or {}
        f_sc = (vals.get('Fundamental Rating Breakdown') or {}).get('score') or (s_rec.get('ep_vals') or {}).get('Fundamental Rating Breakdown')
        v_sc = (vals.get('Valuation') or {}).get('score') or (s_rec.get('ep_vals') or {}).get('Valuation')
        t_sc = (vals.get('Technical Rating Breakdown') or {}).get('score') or (s_rec.get('ep_vals') or {}).get('Technical Rating Breakdown')
        ep_ok = bool(ep.get('passed') or s_rec.get('ep_passed'))
        vwap, dist_v = compute_vwap_info(row)
        vwap_txt = f"VWAP {dist_v:+}%" if dist_v is not None else "VWAP ?"
        ep_txt = f"EP {'✅' if ep_ok else '⚠️'} F:{f_sc or '?'} V:{v_sc or '?'} T:{t_sc or '?'}"
        f_list = filings.get(sym.upper(), [])
        fil_txt = f" | 📰 {f_list[0].get('desc', '')[:40]}" if f_list else ""
        v3 = check_3m_vol_pattern(sym, ref_now.strftime('%Y-%m-%d'))
        if sym in state['summary']:
            state['summary'][sym].update({
                'vol3m_ok': v3['ok'], 'vol_c1': v3['c1_vol'],
                'vol_c2': v3['c2_vol'], 'vol_c3': v3['c3_vol'], 'c1_pct': v3['c1_pct'],
            })
        if not force and not v3['ok']:
            continue
        vol_txt = f"3mVol ✅ ({v3['note']})" if v3['ok'] else f"3mVol ({v3['note']})"
        lines.append(
            f"• {sym}: ₹{row.get('ltp', '?')} (+{row.get('perChange', '?')}%) | T:{row.get('turnover', '?')} | {vwap_txt} | {vol_txt} | {ep_txt}{fil_txt}"
        )
        alerted_now.append(sym)

    if not alerted_now:
        return

    lines.append("")
    lines.append(f"Screener: {CHARTINK_URL}")
    try:
        telegram("\n".join(lines))
    except Exception as exc:
        append(folder / 'delivery.jsonl', {'observed_at': ref_now.isoformat(), 'key': 'CHARTINK_MATCH', 'error': type(exc).__name__})
    else:
        state['chartink_alerted'].extend(alerted_now)
        append(folder / 'chartink_matches.jsonl', {
            'observed_at': ref_now.isoformat(),
            'chartink_count': len(ci_syms),
            'chartink_symbols': sorted(ci_syms.keys()),
            'matched_symbols': alerted_now,
        })


def poll(session, rows, nse_get, now, chartink_pw_fetcher=None):
    ref_now = now()
    stamp = ref_now.isoformat()
    day = stamp[:10]
    force = os.environ.get('FORCE') == '1'
    folder = ROOT / day
    folder.mkdir(parents=True, exist_ok=True)
    state_path = folder / 'state.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {'sent': [], 'tracked': {}, 'summary': {}}
    state.setdefault('summary', {})
    cutoff = prev_market_close(ref_now)
    try:
        data = nse_get(
            session,
            'corporate-announcements?index=equities&from_date='
            + cutoff.strftime('%d-%m-%Y')
            + '&to_date='
            + ref_now.strftime('%d-%m-%Y'),
        )
        filings = filings_since_close(data, cutoff)
        filing_error = None
    except Exception as exc:
        filings, filing_error = {}, type(exc).__name__

    append(folder / 'cycles.jsonl', {
        'observed_at': stamp,
        'group': 'allSec',
        'rows': rows,
        'filing_symbols': sorted(filings.keys()),
        'announcement_error': filing_error,
    })

    current = {r['symbol']: r for r in rows}
    for sym, row in current.items():
        state['tracked'].setdefault(sym, {'first_seen': stamp, 'first_row': row})
    save_state(state_path, state)

    to_fetch = [sym for sym in state['tracked']
                if sym in current or state['summary'].get(sym, {}).get('ep_status') != 'ok']
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {sym: pool.submit(ep_snapshot, sym, '', now().isoformat()) for sym in to_fetch}
        snapshots = {sym: future.result() for sym, future in futures.items()}

    morning_sent = sum(1 for k in state['sent'] if k.endswith(':SNIPER_MORNING'))
    afternoon_sent = sum(1 for k in state['sent'] if k.endswith(':SNIPER_AFTERNOON'))
    already_sent_syms = {k.split(':')[0] for k in state['sent']}
    quote_blocked = False

    for sym in state['tracked']:
        row = current.get(sym)
        if row is None:
            if quote_blocked:
                row = {'symbol': sym, 'quote_error': 'skipped_403'}
            else:
                try:
                    q = nse_get(session, 'quote-equity?symbol=' + quote(sym, safe=''))
                    row = {'symbol': sym, 'ltp': q['priceInfo']['lastPrice']}
                except Exception as exc:
                    row = {'symbol': sym, 'quote_error': type(exc).__name__}
                    quote_blocked = True

        ep = snapshots.get(sym) or {
            'status': state['summary'].get(sym, {}).get('ep_status', 'cached'),
            'passed': state['summary'].get(sym, {}).get('ep_passed', False),
            'mcap_cr': state['summary'].get(sym, {}).get('mcap_cr'),
            'cap_type': state['summary'].get(sym, {}).get('cap_type', ''),
            'values': {},
        }
        matches = filings.get(sym.upper(), [])
        s_prev = state['summary'].get(sym)
        prev_ltp = s_prev.get('last_ltp') if s_prev else None
        next_polls = ((s_prev.get('polls_top20', 0) if s_prev else 0) + (1 if sym in current else 0))
        is_sniper, slot, metrics = (
            evaluate_sniper(row, ep, ref_now, force=force, polls_top20=next_polls, prev_ltp=prev_ltp)
            if sym in current else (False, None, {})
        )
        category = f'SNIPER_{slot}' if is_sniper else None

        ltp_val = row.get('ltp')
        if ltp_val is not None:
            ltp_f = float(ltp_val)
            s = state['summary'].get(sym)
            if s is None:
                vwap_v, dist_v = compute_vwap_info(row)
                try:
                    op_f, lo_f, prev_f = float(row['open_price']), float(row['low_price']), float(row['prev_price'])
                    gap_v = round((op_f - prev_f) / prev_f * 100.0, 2) if prev_f else ''
                    dip_v = round((op_f - lo_f) / op_f * 100.0, 2) if op_f else ''
                except Exception:
                    gap_v, dip_v = '', ''
                s = {
                    'first_seen': stamp[11:19],
                    'last_seen_top20': stamp[11:19] if sym in current else '',
                    'polls_top20': 1 if sym in current else 0,
                    'entry_ltp': ltp_f,
                    'entry_day_pct': row.get('perChange', ''),
                    'gap_pct': gap_v,
                    'dip_pct': dip_v,
                    'entry_vwap': vwap_v if vwap_v is not None else '',
                    'dist_vwap_pct': dist_v if dist_v is not None else '',
                    'peak_ltp': ltp_f,
                    'min_ltp': ltp_f,
                    'day_high': float(row.get('high_price') or ltp_f),
                    'last_ltp': ltp_f,
                    'turnover_at_entry': row.get('turnover', ''),
                    'dist_52w_high_pct': round(float(row['nearWKH']), 2) if row.get('nearWKH') is not None else '',
                    'mcap_cr': ep.get('mcap_cr', ''),
                    'cap_type': ep.get('cap_type', ''),
                    'filing_dt': '',
                    'filing_desc': '',
                    'ep_status': '',
                    'ep_passed': False,
                    'ep_vals': {},
                    'in_chartink': False,
                    'chartink_time': '',
                }
                state['summary'][sym] = s
            else:
                if sym in current:
                    s['last_seen_top20'] = stamp[11:19]
                    s['polls_top20'] += 1
                s['peak_ltp'] = max(float(s['peak_ltp']), ltp_f)
                s['min_ltp'] = min(float(s['min_ltp']), ltp_f)
                if row.get('high_price') is not None:
                    s['day_high'] = max(float(s.get('day_high', ltp_f)), float(row['high_price']))
                s['prev_ltp'] = s.get('last_ltp', ltp_f)
                s['last_ltp'] = ltp_f
            if matches and not s.get('filing_dt'):
                s['filing_dt'] = matches[0].get('an_dt', '')
                s['filing_desc'] = (matches[0].get('desc') or '')[:80]
            if ep.get('mcap_cr') and not s.get('mcap_cr'):
                s['mcap_cr'] = ep.get('mcap_cr')
            if ep.get('cap_type') and not s.get('cap_type'):
                s['cap_type'] = ep.get('cap_type')
            if ep.get('status') == 'ok':
                s['ep_status'] = 'ok'
                s['ep_passed'] = bool(ep.get('passed'))
                s['ep_vals'] = {k: v.get('score') for k, v in (ep.get('values') or {}).items()}
            elif not s.get('ep_status') and ep.get('status'):
                s['ep_status'] = ep.get('status')

        if sym in current or ltp_val is not None:
            append(folder / 'observations.jsonl', {
                'observed_at': now().isoformat(),
                'symbol': sym,
                'in_top20': sym in current,
                'ltp': ltp_val,
                'perChange': row.get('perChange'),
                'turnover': row.get('turnover'),
                'ep_status': ep.get('status'),
                'ep_passed': bool(ep.get('passed')),
                'ep_scores': {k: v.get('score') for k, v in (ep.get('values') or {}).items()},
                'filing_dt': matches[0].get('an_dt') if matches else None,
                'filing_desc': (matches[0].get('desc') or '')[:80] if matches else None,
                'category': category,
            })

        slot_ok = (slot == 'MORNING' and morning_sent < MAX_MORNING_ALERTS) or (
            slot == 'AFTERNOON' and afternoon_sent < MAX_AFTERNOON_ALERTS
        )
        if is_sniper and sym not in already_sent_syms and slot_ok:
            v3 = check_3m_vol_pattern(sym, day)
            if sym in state['summary']:
                state['summary'][sym].update({
                    'vol3m_ok': v3['ok'], 'vol_c1': v3['c1_vol'],
                    'vol_c2': v3['c2_vol'], 'vol_c3': v3['c3_vol'], 'c1_pct': v3['c1_pct'],
                })
            if not force and not v3['ok']:
                continue
            vals = ep.get('values') or {}
            f_sc = (vals.get('Fundamental Rating Breakdown') or {}).get('score', '?')
            v_sc = (vals.get('Valuation') or {}).get('score', '?')
            p_sc = (vals.get('Profitability') or {}).get('score', '?')
            t_sc = (vals.get('Technical Rating Breakdown') or {}).get('score', '?')
            sl = round(float(row['ltp']) * 0.975, 2)
            t1 = round(float(row['ltp']) * 1.05, 2)
            t2 = round(float(row['ltp']) * 1.08, 2)
            if matches:
                f0 = matches[0]
                filing_line = (
                    f"📰 NSE Filing: {f0.get('desc', '')} ({f0.get('an_dt', '')})\n"
                    f"   {(f0.get('attchmntText') or '')[:180]}"
                )
            else:
                filing_line = "📰 NSE Filing (since prev close): None (pure volume breakout)"

            text = (
                f"🎯 SNIPER BUY ({slot}) — MID/SMALL-CAP + EP QUALITY\n"
                f"Stock: {sym} | {ref_now:%d-%b %H:%M:%S} IST\n"
                f"Price: ₹{row['ltp']} (+{row['perChange']}%) | Turnover: {row.get('turnover', '?')}\n"
                f"VWAP: ₹{metrics['vwap']} (LTP {metrics['dist_vwap_pct']:+}% above VWAP)\n"
                f"Open/Low: ₹{row['open_price']} / ₹{row['low_price']} (dip {metrics['dip_pct']}%, gap {metrics['gap_pct']:+}%, near high {metrics['near_hi_pct']}%)\n"
                f"✅ EP Rating: Fund {f_sc}/10 | Val {v_sc}/2 | Prof {p_sc}/2 | Tech {t_sc}/10\n"
                f"📊 3m Open Vol: {v3['note']} (C1:{v3['c1_vol']} C2:{v3['c2_vol']} C3:{v3['c3_vol']}, C1:{v3['c1_pct']}%)\n"
                f"{filing_line}\n"
                f"🎯 Ref levels: Target +5% ₹{t1} / +8% ₹{t2} | SL (-2.5%) ₹{sl}\n"
                f"{ep.get('url', '')}"
            )
            key = f'{sym}:{category}'
            try:
                telegram(text)
            except Exception as exc:
                append(folder / 'delivery.jsonl', {'observed_at': now().isoformat(), 'key': key, 'error': type(exc).__name__})
            else:
                state['sent'].append(key)
                already_sent_syms.add(sym)
                if slot == 'MORNING':
                    morning_sent += 1
                else:
                    afternoon_sent += 1
                save_state(state_path, state)

    # Separate Chartink 09:25-09:45 IST cross-match alert (handles 2-5 min free delay)
    try:
        _check_chartink_matches(
            ref_now, state, current, snapshots, filings, folder,
            force=force, pw_fetcher=chartink_pw_fetcher,
        )
    except Exception as exc:
        print('chartink check failed:', type(exc).__name__, exc, flush=True)

    _write_summary_csv(folder, state)
    save_state(state_path, state)
