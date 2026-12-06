"""All-Securities Day-1 Absorption Sniper (mid/small-cap + VWAP sweet spot + max 2 alerts/day)."""
import csv
import datetime as dt
import json
import os
import time
from pathlib import Path
from urllib.parse import quote
import requests

ROOT = Path(os.getenv('RESEARCH_DIR', 'research'))
MAX_SNIPER_ALERTS = int(os.getenv('MAX_SNIPER_ALERTS', '2'))   # cap to 1-2 high-conviction buys/day
MIN_TURNOVER_CR = float(os.getenv('MIN_TURNOVER_CR', '3.0'))
MAX_TURNOVER_CR = float(os.getenv('MAX_TURNOVER_CR', '15.0'))  # exclude heavy large-caps
MAX_MCAP_CR = float(os.getenv('MAX_MCAP_CR', '20000.0'))       # mid & small cap only
MIN_VWAP_PCT = float(os.getenv('MIN_VWAP_PCT', '1.0'))         # sweet spot: +1% to +3% above VWAP
MAX_VWAP_PCT = float(os.getenv('MAX_VWAP_PCT', '3.0'))
SNIPER_END_HM = (10, 30)                                       # morning window: 09:15 - 10:30 IST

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
    # Never substitute F&O or an index when the required group is unavailable.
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
    # Quality + Value gate learned from SAKSOFT/SOLEX/TRIVENI/CARRARO (no Technical block)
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


def evaluate_sniper(row, ep, ref_now, force=False):
    """Day-1 Open≈Low Absorption + Mid/Small-cap Turnover + VWAP Sweet Spot + EP Quality/Value."""
    hm_now = (ref_now.hour, ref_now.minute)
    if not force and not ((9, 15) <= hm_now <= SNIPER_END_HM):
        return False, {}
    try:
        op = float(row['open_price'])
        lo = float(row['low_price'])
        hi = float(row['high_price'])
        ltp = float(row['ltp'])
        prev = float(row['prev_price'])
        pct = float(row['perChange'])
    except (KeyError, TypeError, ValueError):
        return False, {}
    if op <= 0 or hi <= 0 or prev <= 0:
        return False, {}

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

    metrics = {
        't_cr': round(t_cr, 2),
        'gap_pct': round(gap_pct, 2),
        'dip_pct': round(dip_pct, 2),
        'near_hi_pct': round(near_hi_pct, 2),
        'vwap': vwap,
        'dist_vwap_pct': dist_vwap_pct,
    }
    ok = (
        gap_pct <= 4.0
        and dip_pct <= 0.35
        and near_hi_pct <= 1.5
        and 5.0 <= pct <= 13.0
        and not is_10_uc
        and MIN_TURNOVER_CR <= t_cr <= MAX_TURNOVER_CR
        and dist_vwap_pct is not None
        and MIN_VWAP_PCT <= dist_vwap_pct <= MAX_VWAP_PCT
        and 'large' not in str(ep.get('cap_type') or '').lower()
        and mcap_ok
        and bool(ep.get('passed'))
    )
    return ok, metrics


def append(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def save_state(path, state):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state), encoding='utf-8')
    tmp.replace(path)


def prev_market_close(ref_now):
    """Previous trading day's 15:30 IST (so evening/overnight/weekend filings count for today)."""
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
    """Write a compact ~15 KB daily summary.csv with timing, movement, VWAP, filings, and EP scores."""
    sent_map = {s.split(':')[0]: s.split(':')[1] for s in state.get('sent', [])}
    summary = state.get('summary') or {}
    if not summary:
        return
    fieldnames = [
        'symbol', 'alerted', 'first_seen', 'last_seen_top20', 'polls_top20',
        'entry_ltp', 'entry_day_pct', 'entry_vwap', 'dist_vwap_pct',
        'peak_ltp', 'day_high', 'last_ltp',
        'gain_to_peak_pct', 'gain_to_last_pct', 'max_dd_pct',
        'turnover_at_entry', 'dist_52w_high_pct', 'has_filing', 'filing_dt',
        'filing_desc', 'ep_status', 'ep_passed', 'ge14_passed', *PILLARS,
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
                'first_seen': s['first_seen'],
                'last_seen_top20': s['last_seen_top20'],
                'polls_top20': s['polls_top20'],
                'entry_ltp': entry,
                'entry_day_pct': s.get('entry_day_pct', ''),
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


def poll(session, rows, nse_get, now):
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

    # Compact cycle log (keeps daily zip under ~2 MB)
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

    sniper_sent_count = sum(1 for k in state['sent'] if k.endswith(':SNIPER_BUY'))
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
            'values': {},
        }
        matches = filings.get(sym.upper(), [])
        is_sniper, metrics = evaluate_sniper(row, ep, ref_now, force=force) if sym in current else (False, {})
        category = 'SNIPER_BUY' if is_sniper else None

        # Update rolling summary for summary.csv
        ltp_val = row.get('ltp')
        if ltp_val is not None:
            ltp_f = float(ltp_val)
            s = state['summary'].get(sym)
            if s is None:
                vwap_v, dist_v = compute_vwap_info(row)
                s = {
                    'first_seen': stamp[11:19],
                    'last_seen_top20': stamp[11:19] if sym in current else '',
                    'polls_top20': 1 if sym in current else 0,
                    'entry_ltp': ltp_f,
                    'entry_day_pct': row.get('perChange', ''),
                    'entry_vwap': vwap_v if vwap_v is not None else '',
                    'dist_vwap_pct': dist_v if dist_v is not None else '',
                    'peak_ltp': ltp_f,
                    'min_ltp': ltp_f,
                    'day_high': float(row.get('high_price') or ltp_f),
                    'last_ltp': ltp_f,
                    'turnover_at_entry': row.get('turnover', ''),
                    'dist_52w_high_pct': round(float(row['nearWKH']), 2) if row.get('nearWKH') is not None else '',
                    'filing_dt': '',
                    'filing_desc': '',
                    'ep_status': '',
                    'ep_passed': False,
                    'ep_vals': {},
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
                s['last_ltp'] = ltp_f
            if matches and not s.get('filing_dt'):
                s['filing_dt'] = matches[0].get('an_dt', '')
                s['filing_desc'] = (matches[0].get('desc') or '')[:60]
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
                'category': category,
            })

        key = f'{sym}:SNIPER_BUY'
        if is_sniper and key not in state['sent'] and sniper_sent_count < MAX_SNIPER_ALERTS:
            vals = ep.get('values') or {}
            f_sc = (vals.get('Fundamental Rating Breakdown') or {}).get('score', '?')
            t_sc = (vals.get('Technical Rating Breakdown') or {}).get('score', '?')
            v_sc = (vals.get('Valuation') or {}).get('score', '?')
            p_sc = (vals.get('Profitability') or {}).get('score', '?')
            sl = round(float(row['ltp']) * 0.985, 2)
            t1 = round(float(row['ltp']) * 1.03, 2)
            t2 = round(float(row['ltp']) * 1.05, 2)
            if matches:
                f0 = matches[0]
                filing_line = f"📰 NSE Filing: {f0.get('desc', '')} ({f0.get('an_dt', '')})"
            else:
                filing_line = "📰 NSE Filing: None (pure volume absorption breakout)"

            text = (
                f"🎯 SNIPER BUY #{sniper_sent_count + 1}/{MAX_SNIPER_ALERTS} — DAY-1 ABSORPTION\n"
                f"Stock: {sym} | {ref_now:%d-%b %H:%M:%S} IST\n"
                f"Price: ₹{row['ltp']} (+{row['perChange']}%) | Turnover: {row.get('turnover', '?')}\n"
                f"VWAP: ₹{metrics['vwap']} (LTP {metrics['dist_vwap_pct']:+}% above VWAP)\n"
                f"Open≈Low: ₹{row['open_price']} / ₹{row['low_price']} (dip {metrics['dip_pct']}%, gap {metrics['gap_pct']:+}%, near high {metrics['near_hi_pct']}%)\n"
                f"EP Quality/Value: Fund {f_sc}/10 | Val {v_sc}/2 | Prof {p_sc}/2 | Tech {t_sc}/10\n"
                f"{filing_line}\n"
                f"🎯 Ref levels: Target +3% ₹{t1} / +5% ₹{t2} | Strict SL (-1.5%) ₹{sl}\n"
                f"{ep.get('url', '')}"
            )
            try:
                telegram(text)
            except Exception as exc:
                append(folder / 'delivery.jsonl', {'observed_at': now().isoformat(), 'key': key, 'error': type(exc).__name__})
            else:
                state['sent'].append(key)
                sniper_sent_count += 1
                save_state(state_path, state)

    _write_summary_csv(folder, state)
    save_state(state_path, state)
