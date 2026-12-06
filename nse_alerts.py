import os, re, sys, time, json, difflib, datetime, atexit, requests
from urllib.parse import urlparse, quote
from bs4 import BeautifulSoup

# Flush stdout immediately so GitHub Actions shows live progress
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
FORCE = os.environ.get("FORCE") == "1"      # 1 = single test cycle, ignores market hours
ORDERS_ONLY = os.environ.get("ORDERS_ONLY") == "1"   # evening mode: only order filings
END_AT = tuple(int(v) for v in (os.environ.get("END_AT") or "15:30").split(":"))
GROUP, TOP_N, POLL = "allSec", 10, 60
PROFILE = "https://mmb.moneycontrol.com/arvind151-user-profile-617276696e64313531.html"

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
START = time.time()
MAX_RUNTIME = 5 * 3600
TIME_RE = re.compile(r"(\d{1,2}:\d{2}\s*[AP]M)\s+([A-Z][a-z]{2})\s+(\d{1,2})(?:st|nd|rd|th)")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
H = {"User-Agent": UA, "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8"}
BROWSER_H = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Referer": "https://www.moneycontrol.com/",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-site",
}
NSE_HTML_H = {
    **H,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}
NSE_API_H = {
    **H,
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
}


def now():
    return datetime.datetime.now(IST)


def hm():
    n = now()
    return (n.hour, n.minute)


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)


def send(t):
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": CHAT_ID, "text": t[:4000]}, timeout=15)
    except Exception as e:
        log(f"telegram failed: {type(e).__name__}")


# ---------- Shared Playwright browser (NEVER start sync_playwright() twice) ----------
last_html = ""
_pw = _browser = _page = None
_nse_ctx = _nse_page = None


def _ensure_browser():
    global _pw, _browser
    if _browser is None:
        from playwright.sync_api import sync_playwright
        _pw = sync_playwright().start()
        _browser = _pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
    return _browser


def _close_nse_page():
    global _nse_ctx, _nse_page
    try:
        if _nse_ctx:
            _nse_ctx.close()
    except Exception:
        pass
    _nse_ctx = _nse_page = None


def close_browser():
    global _pw, _browser, _page
    _close_nse_page()
    try:
        if _browser:
            _browser.close()
        if _pw:
            _pw.stop()
    except Exception:
        pass
    _pw = _browser = _page = None


atexit.register(close_browser)


# ---------- NSE (curl_cffi Chrome TLS + domain redirect handling + safe Playwright fallback) ----------
_nse_sess = None
_nse_pw_dead = False   # circuit-breaker for current poll cycle if Akamai blocks/tarpits Playwright


def _new_http_session():
    if cffi_requests is not None:
        return cffi_requests.Session(impersonate="chrome")
    return requests.Session()


def _warm_nse_session(s):
    """Warm up cookies on NSE homepage + top-gainers page and track redirected domain (.com vs .in)."""
    base = "https://www.nseindia.com"
    try:
        r1 = s.get(base, headers=NSE_HTML_H, timeout=12, allow_redirects=True)
        parsed = urlparse(str(r1.url))
        if parsed.scheme and parsed.netloc:
            base = f"{parsed.scheme}://{parsed.netloc}"
        log(f"nse warmup home: HTTP {r1.status_code} -> {base}")
    except Exception as e:
        log(f"nse warmup home warning: {type(e).__name__} {e}")
    time.sleep(0.8)
    try:
        r2 = s.get(
            f"{base}/market-data/top-gainers-losers",
            headers={**NSE_HTML_H, "Referer": f"{base}/"},
            timeout=12,
            allow_redirects=True,
        )
        parsed2 = urlparse(str(r2.url))
        if parsed2.scheme and parsed2.netloc:
            base = f"{parsed2.scheme}://{parsed2.netloc}"
        log(f"nse warmup gainers page: HTTP {r2.status_code} -> {base}")
    except Exception as e:
        log(f"nse warmup page warning: {type(e).__name__} {e}")
    time.sleep(0.8)
    s._nse_base = base
    return s


def nse_session(force_refresh=False):
    global _nse_sess
    if _nse_sess is None or force_refresh:
        _nse_sess = _warm_nse_session(_new_http_session())
    return _nse_sess


def _nse_playwright_get(p):
    """Fallback: fetch NSE JSON inside shared Chromium browser with strict 15s timeout."""
    global _nse_ctx, _nse_page, _nse_pw_dead
    if _nse_pw_dead:
        raise RuntimeError("NSE Playwright fallback skipped (already blocked/timed out this cycle)")
    try:
        if _nse_page is None:
            browser = _ensure_browser()
            _nse_ctx = browser.new_context(
                user_agent=UA,
                locale="en-IN",
                viewport={"width": 1366, "height": 900},
            )
            _nse_page = _nse_ctx.new_page()
            _nse_page.set_default_timeout(15000)
            _nse_page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            log("nse playwright: loading top-gainers-losers...")
            _nse_page.goto(
                "https://www.nseindia.com/market-data/top-gainers-losers",
                wait_until="domcontentloaded",
                timeout=20000,
            )
            _nse_page.wait_for_timeout(2000)
            log(f"nse playwright: landed on {_nse_page.url}")

        res = _nse_page.evaluate(
            """async (path) => {
                const ctrl = new AbortController();
                const timer = setTimeout(() => ctrl.abort(), 15000);
                try {
                    const r = await fetch('/api/' + path, {
                        credentials: 'include',
                        signal: ctrl.signal,
                        headers: { 'Accept': 'application/json, text/plain, */*' }
                    });
                    const text = await r.text();
                    return { status: r.status, url: r.url, text };
                } finally {
                    clearTimeout(timer);
                }
            }""",
            p,
        )
        if res["status"] != 200:
            _nse_pw_dead = True
            raise RuntimeError(f"Playwright NSE HTTP {res['status']} for {res['url']}")
        return json.loads(res["text"])
    except Exception:
        _nse_pw_dead = True
        _close_nse_page()
        raise


def nse_get(s, p):
    base = getattr(s, "_nse_base", "https://www.nseindia.com")
    headers = {
        **NSE_API_H,
        "Referer": f"{base}/market-data/top-gainers-losers",
        "Origin": base,
    }
    try:
        r = s.get(f"{base}/api/{p}", headers=headers, timeout=12, allow_redirects=True)
    except Exception as e:
        log(f"nse_get {p} error: {type(e).__name__} {e}; trying Playwright fallback")
        return _nse_playwright_get(p)

    if r.status_code in (401, 403):
        log(f"nse_get {p} HTTP {r.status_code} on {r.url}; refreshing cookies once")
        _warm_nse_session(s)
        base = getattr(s, "_nse_base", base)
        headers["Referer"] = f"{base}/market-data/top-gainers-losers"
        headers["Origin"] = base
        r = s.get(f"{base}/api/{p}", headers=headers, timeout=12, allow_redirects=True)

    if r.status_code in (401, 403):
        log(f"nse_get {p} still HTTP {r.status_code} on {r.url}; trying Playwright fallback")
        return _nse_playwright_get(p)

    r.raise_for_status()
    return r.json()


def gainers(s):
    d = nse_get(s, "live-analysis-variations?index=gainers")
    from gainer_beta import all_security_rows
    return all_security_rows(d)


def active_value(s):
    try:
        d = nse_get(s, "live-analysis-most-active-securities?index=value")
        return {x["symbol"] for x in d["data"]}
    except Exception:
        return set()


def find(d, name):
    if isinstance(d, dict):
        for k, v in d.items():
            if name in k.lower() and not isinstance(v, (dict, list)):
                return v
        for v in d.values():
            r = find(v, name)
            if r is not None:
                return r
    elif isinstance(d, list):
        for v in d:
            r = find(v, name)
            if r is not None:
                return r
    return None


def breadth(s):
    try:
        t = nse_get(s, "live-analysis-stocksTraded")
        return f"Advances {find(t, 'advance')} | Declines {find(t, 'decline')}"
    except Exception:
        return "Breadth unavailable"


# ---------- Moneycontrol fetch ----------
def fetch_profile():
    """keep ONE headless browser open and reload the profile each poll (always the live page)"""
    global _page
    try:
        if _page is None:
            browser = _ensure_browser()
            ctx = browser.new_context(user_agent=UA, locale="en-IN", viewport={"width": 1366, "height": 900})
            _page = ctx.new_page()
            _page.route("**/*", lambda route: route.abort()
                        if route.request.resource_type in ("image", "media", "font") else route.continue_())
            _page.goto(PROFILE, wait_until="domcontentloaded", timeout=60000)
        else:
            _page.reload(wait_until="domcontentloaded", timeout=60000)
        try:
            _page.wait_for_function("document.body && document.body.innerText.includes('Follow Post')",
                                    timeout=25000)
        except Exception:
            _page.wait_for_timeout(5000)
        return _page.content()
    except Exception:
        close_browser()      # next poll starts a fresh browser
        raise


NOISE_RE = re.compile(r"^(?:[+\-]?[\d,.]+\s*%?|\(?[+\-]?[\d,.]+%\)?|(?:NSE|BSE)\b.*|[:|•·\-]+|Follow|Following|"
                      r"[A-Za-z]+ Member)$", re.I)
ENDS = ("share", "follow post", "offensive", "reply_all", "reply")


def pick_stock(lines, i):
    """stock name = first real text line above the username, skipping price / % / NSE / Follow lines"""
    for j in range(i - 1, max(i - 12, -1), -1):
        if lines[j].lower().startswith("arvind151"):
            k = j - 1
            while k >= 0 and k > j - 8 and NOISE_RE.match(lines[k]):
                k -= 1
            if k >= 0 and not NOISE_RE.match(lines[k]):
                return lines[k]
            break
    for j in range(i - 1, max(i - 12, -1), -1):          # older layout: name sits above the Follow button
        if lines[j] == "Follow" and j > 0 and not NOISE_RE.match(lines[j - 1]):
            return lines[j - 1]
    return ""


def post_ts(p):
    try:
        t = datetime.datetime.strptime(f"{p['date']} {now().year} {p['time'].upper().replace(' ', '')}",
                                       "%b %d %Y %I:%M%p").replace(tzinfo=IST)
        if t > now() + datetime.timedelta(days=2):
            t = t.replace(year=t.year - 1)
        return t
    except Exception:
        return None


def parse_posts(html):
    """Line-based parser: works even if time and date sit in separate elements."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [l.strip() for l in soup.get_text("\n").split("\n") if l.strip()]
    posts, keys = [], set()
    for i, l in enumerate(lines):
        m = TIME_RE.search(l)
        body_from = i + 1
        if not m and i + 1 < len(lines):
            m = TIME_RE.search(l + " " + lines[i + 1])
            body_from = i + 2
            if m and not re.search(r"\d{1,2}:\d{2}\s*[AP]M", l):
                m = None
        if not m:
            continue
        window = lines[body_from: body_from + 40]
        if not any(x.lower() in ENDS or "reply_all" in x.lower() for x in window):
            continue
        stock = pick_stock(lines, i) or "(stock not detected)"
        body = []
        for x in lines[body_from:]:
            xl = x.lower()
            if xl in ENDS or xl.startswith("reply_all"):
                break
            if " reply_all" in xl:
                body.append(x[: xl.index(" reply_all")])
                break
            body.append(x)
        text = " ".join(" ".join(body).split())          # collapse the double spaces
        post = {"stock": stock, "time": m.group(1), "date": f"{m.group(2)} {int(m.group(3))}", "text": text}
        post["ts"] = post_ts(post)
        k = (post["stock"], post["time"], post["date"], post["text"][:60])
        if k not in keys:
            keys.add(k)
            posts.append(post)
    if all(p["ts"] for p in posts):
        posts.sort(key=lambda p: p["ts"], reverse=True)    # newest first, whatever order the page uses
    return posts


def debug_info(html):
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    txt = " ".join(soup.get_text(" ").split())
    return (f"html_len={len(html or '')} follow_post={txt.count('Follow Post')} "
            f"platinum={txt.count('Platinum')} text_start={txt[:250]!r}")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def same_stock(sym, name):
    a, b = norm(sym), norm(name)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and (b.startswith(a[:5]) or a.startswith(b[:5])):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() > 0.8


# ---------- Order-win watcher (NSE corporate announcements) ----------
ORDER_WORDS = ("bagging", "receiving of order")
VAL_RE = re.compile(r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d+)?)\s*(?:Crores?|Cr)\b", re.I)
order_seen, order_today, order_ready = set(), {}, False


# ---------- PDF reading (order value, client, timeline) ----------
AMT_RE = re.compile(
    r"(Rs\.?|INR|₹|USD|US\$|\$)\s*([\d,]+(?:\.\d+)?)\s*"
    r"(crores?|crs?\b\.?|lakhs?|lacs?|million|mn\b|billion|bn\b)", re.I)
CAP_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(MWp|MWh|MW|GWh|GW|KW|MVA)\b", re.I)
DUR_RE = re.compile(r"(\d+\s*(?:months?|years?|days?)\b|FY\s?\d{2,4}\s*[-–]\s*\d{2,4}|"
                    r"financial year\s*\d{4}\s*[-–]\s*\d{2,4})", re.I)
ORG_RE = re.compile(r"(?:from|by|awarded by|received from)\s+([A-Z][A-Za-z&.()' ,-]{3,90}?"
                    r"(?:Limited|Ltd\.?|Corporation|Authority|Board|Government|Department|Ministry|NHAI|ONGC)(?: of India)?\)?)")


def pdf_text(url):
    """download the filing PDF from NSE's archive host and return its text ('' if not possible)"""
    try:
        url = (url or "").strip()
        if not url.startswith(("https://nsearchives.nseindia.com/", "https://nsearchives.nseindia.in/")):
            return ""
        s = nse_session()
        base = getattr(s, "_nse_base", "https://www.nseindia.com")
        r = s.get(url, headers={"User-Agent": UA, "Referer": f"{base}/"}, timeout=20, allow_redirects=True)
        if r.status_code != 200 or len(r.content) > 8_000_000:
            return ""
        from pypdf import PdfReader
        import io
        rd = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in rd.pages[:8])
    except Exception as e:
        log(f"pdf failed: {type(e).__name__}")
        return ""


def parse_filing(text):
    """pull order values, capacity, client and timeline out of the filing text"""
    flat = " ".join(text.split())
    out = {"inr_cr": [], "usd_m": [], "gst": False, "cap": None, "client": None, "when": None}
    seen = set()
    for m in AMT_RE.finditer(flat):
        cur, num, unit = m.group(1).upper(), float(m.group(2).replace(",", "")), m.group(3).lower()
        if cur in ("RS", "RS.", "INR", "₹"):
            if unit.startswith(("cr", "crs")): v = num
            elif unit.startswith(("lakh", "lac")): v = num / 100
            elif unit.startswith(("million", "mn")): v = num / 10
            else: v = num * 100                      # billion
            key = round(v, 2)
            if key not in seen:
                seen.add(key); out["inr_cr"].append(v)
            if "gst" in flat[m.end(): m.end() + 40].lower():
                out["gst"] = True
        else:
            v = num if unit.startswith(("million", "mn")) else (num * 1000 if unit.startswith(("billion", "bn")) else None)
            if v and ("usd", round(v, 2)) not in seen:
                seen.add(("usd", round(v, 2))); out["usd_m"].append(v)
    c = CAP_RE.search(flat)
    if c:
        out["cap"] = f"{c.group(1)} {c.group(2)}"
    low = flat.lower()
    i = low.find("time period")
    seg = flat[i: i + 300] if i >= 0 else ""
    d = DUR_RE.search(seg)
    if d:
        tail = seg[d.start(): d.start() + 90]
        out["when"] = re.sub(r"\s+\d$", "", re.split(r"Broad consideration|Whether", tail)[0].strip(" .;,"))
    o = ORG_RE.search(flat)
    if o:
        out["client"] = o.group(1).replace('"', "").strip(" ,.")
    j = low.find("entity awarding")
    if j >= 0 and not out["client"]:
        seg = flat[j + 15: j + 200]
        k = re.search(r"(?:\)|;)\s*([A-Z][^.]{4,80}?)\s+(?:Significant|Whether|2\b)", seg)
        if k:
            out["client"] = k.group(1).replace('"', "").strip(" ,.")
    if out["client"]:
        out["client"] = out["client"].replace('"', "").replace("\u201c", "").replace("\u201d", "")
    return out


def mcap_info(s, sym):
    """returns (market cap in Rs Cr, last price, % change) or None"""
    try:
        d = nse_get(s, "quote-equity?symbol=" + quote(sym))
        price = float(d["priceInfo"]["lastPrice"])
        pc = d["priceInfo"].get("pChange")
        shares = float(d["securityInfo"]["issuedSize"])
        return price * shares / 1e7, price, pc
    except Exception:
        return None


def order_msg(s, x):
    sym = x.get("symbol", "?")
    text = x.get("attchmntText", "") or ""
    doc = pdf_text(x.get("attchmntFile"))
    info = parse_filing(doc + "\n" + text) if (doc or text) else None
    scanned = not doc.strip()
    vals = info["inr_cr"] if info else []
    val = max(vals) if vals else None
    quote_data = mcap_info(s, sym)

    L = [f"🏗 ORDER WIN: {sym}", f"🕒 Filed: {x.get('an_dt', '?')}"]
    if info and info["client"]:
        L.append(f"👤 Client: {info['client']}")
    if val:
        extra = " (incl. GST)" if info["gst"] else ""
        more = f"  [other amounts in filing: {', '.join(f'₹{v:,.2f}' for v in vals if v != val)} Cr]" if len(vals) > 1 else ""
        L.append(f"💰 Order value: ₹{val:,.2f} Cr{extra}{more}")
    elif info and info["usd_m"]:
        L.append(f"💰 Order value: US${max(info['usd_m']):,.1f} million (not converted)")
    else:
        why = "PDF has no readable text, open it" if scanned else "company has not stated a value in the filing"
        L.append(f"💰 Order value: not disclosed ({why})")
    if info and info["cap"]:
        L.append(f"⚡ Size: {info['cap']}")
    if info and info["when"]:
        L.append(f"⏳ Timeline: {info['when']}")
    if quote_data:
        mc, price, pc = quote_data
        L.append(f"📊 Price now: {price} ({pc}% today) | Market cap: ₹{mc:,.0f} Cr")
        if val:
            pct = val / mc * 100
            tag = "🔥 BIG for its size" if pct >= 10 else ("👍 meaningful" if pct >= 3 else "😐 small vs market cap")
            L.append(f"📐 Order = {pct:.1f}% of market cap  {tag}")
    L.append(f"📝 {text[:300]}")
    if x.get("attchmntFile"):
        L.append("📎 " + x["attchmntFile"])
    L.append("⚠️ Auto-read from the filing, so verify in the PDF. Value may include GST.")
    return sym, "\n".join(L)


def last_close():
    """most recent weekday 15:30 IST that has already passed"""
    d = now().replace(hour=15, minute=30, second=0, microsecond=0)
    if d > now():
        d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d


def filed_at(x):
    try:
        return datetime.datetime.strptime(x.get("an_dt", ""), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
    except Exception:
        return None


def poll_orders():
    global order_ready
    s = nse_session()
    data = nse_get(s, "corporate-announcements?index=equities")
    if isinstance(data, dict):
        data = data.get("data", [])
    items = [x for x in data if any(w in (x.get("desc") or "").lower() for w in ORDER_WORDS)]
    log(f"orders poll ok: {len(data)} total announcements, {len(items)} order filings")
    new = []
    for x in items:
        k = (x.get("symbol"), x.get("an_dt"), x.get("desc"))
        if k not in order_seen:
            order_seen.add(k)
            new.append(x)
    if not order_ready:
        order_ready = True
        if FORCE:
            new = new[:3]
            send(f"ℹ️ Order watcher OK: {len(items)} order filings in current NSE feed.")
        else:
            # catch-up: send filings made since the last market close (evening / overnight / pre-market)
            lc = last_close()
            new = [x for x in new if (filed_at(x) or lc) > lc]
            if new:
                send(f"🌙 Catch-up: {len(new)} order filing(s) since last close ({lc:%d-%b %H:%M}).")
    for x in reversed(new):
        sym, msg = order_msg(s, x)
        order_today[sym] = x
        send(msg)


# ---------- state ----------
seen_posts, arvind_today = set(), {}
seen_top, current, last, hot = {}, set(), {}, set()
rows, started, bumper_sent, summary_done = [], False, set(), False
today = f"{now():%b} {now().day}"


def bumper_check():
    for x in rows:
        if x["symbol"] in order_today and (x["symbol"], "order") not in bumper_sent:
            bumper_sent.add((x["symbol"], "order"))
            send(f"🏗🔥 ORDER WIN + TOP GAINER 🔥🏗\n\nStock: {x['symbol']}\n"
                 f"✅ NSE top {TOP_N} gainers: {x['ltp']} (+{x['perChange']}%)\n"
                 f"✅ Order filing today at {order_today[x['symbol']].get('an_dt', '?')}\n\n"
                 f"⚠️ Price may already reflect the news. Check chart and set a stop-loss.")
        for name, p in arvind_today.items():
            if same_stock(x["symbol"], name) and x["symbol"] not in bumper_sent:
                bumper_sent.add(x["symbol"])
                hot_tag = "  💰 high traded value" if x["symbol"] in hot else ""
                send(f"🚨🔥 BUMPER ALERT 🔥🚨\n\nStock: {x['symbol']}\n"
                     f"✅ NSE top {TOP_N} gainers: {x['ltp']} (+{x['perChange']}%){hot_tag}\n"
                     f"✅ Arvind151 comment [{p['time']}]: \"{p['text'][:300]}\"\n\n"
                     f"⚠️ Name match is automatic ({name} ↔ {x['symbol']}), please verify. "
                     f"Check the chart and set a stop-loss before any trade.")


arvind_base, arvind_fail, arvind_warn_at, arvind_last = False, 0, 0.0, "none yet"


def poll_arvind():
    global arvind_base, arvind_fail, arvind_warn_at, arvind_last, last_html
    try:
        last_html = fetch_profile()
        posts = parse_posts(last_html)
        if not posts:
            raise ValueError("no posts parsed")
    except Exception as e:
        arvind_fail += 1
        log(f"arvind poll failed: {type(e).__name__} {e} | consecutive: {arvind_fail}")
        if (FORCE or arvind_fail >= 3) and time.time() - arvind_warn_at > 1800:
            arvind_warn_at = time.time()
            send(f"⚠️ Arvind watcher failing ({arvind_fail}x): {type(e).__name__} {str(e)[:120]}\n"
                 + debug_info(last_html)[:500])
        return
    if arvind_fail >= 3:
        send("✅ Arvind watcher recovered")
    arvind_fail = 0
    top = posts[0]
    arvind_last = f"{top['stock']} @ {top['time']} {top['date']}"
    log(f"arvind poll ok: {len(posts)} posts, top = {arvind_last}")
    if not arvind_base:
        send(f"👤 Arvind151 latest comment\nStock: {top['stock']}\nTime: {top['time']} {top['date']}\n💬 {top['text'][:500]}")
        for q in posts:
            seen_posts.add((q["stock"], q["time"], q["date"], q["text"][:60]))
        arvind_base = True
    else:
        for p in reversed(posts):
            k = (p["stock"], p["time"], p["date"], p["text"][:60])
            if k in seen_posts:
                continue
            seen_posts.add(k)
            if p["date"] != today:
                continue                       # old comment that just appeared on the page: no alert
            send(f"👤 Arvind151 NEW comment\nStock: {p['stock']}\nTime: {p['time']} {p['date']}\n💬 {p['text'][:500]}")
    for p in posts:
        if p["date"] == today:
            arvind_today[p["stock"]] = p



def fetch_chartink_playwright(url):
    """Use shared Playwright browser to intercept Chartink's live /screener/process JSON."""
    browser = _ensure_browser()
    ctx = browser.new_context(user_agent=UA, locale="en-IN", viewport={"width": 1366, "height": 900})
    page = ctx.new_page()
    captured = []

    def on_resp(resp):
        if "/screener/process" in resp.url and resp.status == 200:
            try:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    captured.extend(data["data"])
            except Exception:
                pass

    page.on("response", on_resp)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(4500)
        if not captured:
            # Fallback: parse visible DataTables rows if XHR already completed
            rows = page.evaluate("""() => {
                const trs = Array.from(document.querySelectorAll('table tbody tr'));
                return trs.map(tr => {
                    const tds = Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim());
                    return tds.length >= 3 ? { nsecode: tds[2] } : null;
                }).filter(Boolean);
            }""")
            if rows:
                captured.extend(rows)
        return captured
    finally:
        try:
            ctx.close()
        except Exception:
            pass

def poll_nse():
    global rows, hot
    from gainer_beta import poll
    s = nse_session()
    rows = gainers(s)
    log(f"nse gainers ok: {len(rows)} rows")
    poll(s, rows, nse_get, now, chartink_pw_fetcher=fetch_chartink_playwright)


# ---------- main loop ----------
def main():
    global _nse_pw_dead
    log(f"starting nse_alerts (FORCE={FORCE}, ORDERS_ONLY={ORDERS_ONLY}, END_AT={END_AT}, curl_cffi={cffi_requests is not None})")
    while True:
        _nse_pw_dead = False
        market_over = hm() >= END_AT and not FORCE
        if market_over or time.time() - START > MAX_RUNTIME:
            send("⏹ Watch stopped (end time or job time limit reached).")
            break

        try:
            if not ORDERS_ONLY:
                poll_arvind()
        except Exception as e:
            log(f"arvind crashed: {type(e).__name__} {e}")
        if FORCE and last_html:
            with open("debug_moneycontrol.html", "w", encoding="utf-8") as f:
                f.write(last_html)

        try:
            poll_orders()
        except Exception as e:
            log(f"orders failed: {type(e).__name__} {e}")

        if not ORDERS_ONLY and (FORCE or hm() >= (9, 15)):
            try:
                poll_nse()
            except Exception as e:
                log(f"nse failed: {type(e).__name__} {e}")

        if FORCE:
            send("✅ Test cycle finished")
            break
        time.sleep(15 if (9, 14) <= hm() <= (9, 17) else POLL)


if __name__ == "__main__":
    main()
