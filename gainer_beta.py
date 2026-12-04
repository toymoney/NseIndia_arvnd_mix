"""All-Securities + filings since previous market close; EquityPandit is an observational beta."""
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote, urlparse
import requests

ROOT = Path(os.getenv('RESEARCH_DIR', 'research'))
THRESHOLDS = {
    'Fundamental Rating Breakdown': 6.6, 'Profitability': 1.9,
    'Valuation': .3, 'Leverage & Liquidity': 1.4, 'Growth': 1.,
    'Earnings Quality': .6, 'Efficiency & Safety': 1.5,
    'Technical Rating Breakdown': 7.4, 'Trend Structure': 2.,
    'Momentum': 1.4, 'Volatility Profile': .4, 'Volume Confirmation': 1.2,
    'Breakout Positioning': 1.4, 'Regime Check': 1.1,
}
_cache = {}


def all_security_rows(payload):
    # Never substitute F&O or an index when the required group is unavailable.
    group = payload.get('allSec')
    if not isinstance(group, dict) or not isinstance(group.get('data'), list):
        raise ValueError('NSE All Securities (allSec) missing; refusing index fallback')
    return [r for r in group['data'] if r.get('symbol')]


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
                # Compare displayed one-decimal scores, retain exact raw scores too.
                values[item['label']] = {'score': float(format(float(item['score']), '.1f')),
                                         'raw_score': item['score'], 'maximum': float(item['max']),
                                         'description': item.get('desc'), 'detail': item.get('detail')}
    complete = all(k in values for k in THRESHOLDS)
    passed = complete and all(values[k]['score'] == v for k, v in THRESHOLDS.items())
    return {'status': 'ok' if complete else 'ratings_missing', 'values': values, 'passed': passed,
            'source_updated_at': data.get('updatedAt'), 'source_calculated_at': data.get('calculatedAt'),
            'raw_rating_response': payload}


_codes = {}
API = 'https://uapi.equitypandit.com/serve/api/v1/market-scans/stocks'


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
            result['search_match'] = matches[0]
        r = requests.get(API + '/' + str(_codes[symbol]) + '/ratings', timeout=12)
        r.raise_for_status()
        result.update(parse_ratings(r.json(), symbol))
        result['url'] = 'https://www.equitypandit.com/share-price/' + quote(symbol.lower(), safe='')
    except Exception as exc:
        result['error'] = type(exc).__name__
    _cache[symbol] = (time.monotonic(), result)
    return result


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
    r = requests.post('https://api.telegram.org/bot' + os.environ['TELEGRAM_TOKEN'] + '/sendMessage',
                      json={'chat_id': os.environ['TELEGRAM_CHAT_ID'], 'text': text[:4000]}, timeout=15)
    r.raise_for_status()
    if not r.json().get('ok'):
        raise RuntimeError('Telegram did not accept message')


def alert_category(ep):
    return 'ALL_PASSED' if ep.get('passed') else 'RULES_1_AND_3_BETA'


def poll(session, rows, nse_get, now):
    ref_now = now()
    stamp = ref_now.isoformat()
    day = stamp[:10]
    folder = ROOT / day
    folder.mkdir(parents=True, exist_ok=True)
    state_path = folder / 'state.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {'sent': [], 'tracked': {}}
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
    # Preserve every raw row before slow external enrichment starts.
    append(folder / 'cycles.jsonl', {'observed_at': stamp, 'group': 'allSec', 'rows': rows,
                                    'announcements': filings, 'announcement_error': filing_error})
    current = {r['symbol']: r for r in rows}
    for sym, row in current.items():
        state['tracked'].setdefault(sym, {'first_seen': stamp, 'first_row': row})
    save_state(state_path, state)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {sym: pool.submit(ep_snapshot, sym, '', now().isoformat()) for sym in state['tracked']}
        snapshots = {sym: future.result() for sym, future in futures.items()}
    for sym in state['tracked']:
        row = current.get(sym)
        if row is None:
            try:
                q = nse_get(session, 'quote-equity?symbol=' + quote(sym, safe=''))
                row = {'symbol': sym, 'ltp': q['priceInfo']['lastPrice'], 'quote': q}
            except Exception as exc:
                row = {'symbol': sym, 'quote_error': type(exc).__name__}
        ep = snapshots[sym]
        matches = filings.get(sym.upper(), [])
        eligible = sym in current and bool(matches)
        category = alert_category(ep) if eligible else None
        record = {'observed_at': now().isoformat(), 'gainer_observed_at': stamp, 'symbol': sym,
                  'in_all_securities_gainers': sym in current, 'nse': row, 'equitypandit': ep,
                  'announcements': matches, 'announcement_error': filing_error, 'category': category}
        append(folder / 'observations.jsonl', record)
        key = sym + ':' + str(category)
        if category and key not in state['sent']:
            filing = matches[0]
            title = '✅ ALL 3 RULES PASSED (EP BETA)' if ep.get('passed') else '🧪 RULES 1 + 3 PASSED — EP BETA'
            scores = '; '.join(f"{k}: {v['score']}/{v['maximum']}" for k, v in ep.get('values', {}).items())
            text = (f"{title}\n{sym} | {now():%d-%b %H:%M:%S} IST\n"
                    f"All Securities gainer: ₹{row.get('ltp', '?')} ({row.get('perChange', '?')}%)\n"
                    f"NSE filing: {filing.get('desc', '')}\nFiled: {filing.get('an_dt', '')}\n"
                    f"{filing.get('attchmntText', '')[:250]}\n{filing.get('attchmntFile', '')}\n"
                    f"EquityPandit: {ep['status']} | {'exact scores matched' if ep.get('passed') else 'exact scores not matched or unavailable'}\n"
                    f"{scores}\n{ep.get('url', '')}\nSource update: {ep.get('source_updated_at', 'unknown')}. Paper observation; filing presence is not a bullish-news assessment.")
            try:
                telegram(text)
            except Exception as exc:
                append(folder / 'delivery.jsonl', {'observed_at': now().isoformat(), 'key': key, 'error': type(exc).__name__})
            else:
                state['sent'].append(key)
                save_state(state_path, state)
    save_state(state_path, state)
