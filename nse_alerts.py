import os, re, time, difflib, datetime, requests
from bs4 import BeautifulSoup

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
FORCE = os.environ.get("FORCE") == "1"      # 1 = single test cycle, ignores market hours
ORDERS_ONLY = os.environ.get("ORDERS_ONLY") == "1"   # evening mode: only order filings
END_AT = tuple(int(v) for v in (os.environ.get("END_AT") or "15:30").split(":"))
GROUP, TOP_N, POLL = "FOSec", 10, 60
PROFILE = "https://mmb.moneycontrol.com/arvind151-user-profile-617276696e64313531.html"

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
START = time.time()
MAX_RUNTIME = 5 * 3600 + 50 * 60
TIME_RE = re.compile(r"(\d{1,2}:\d{2}\s*[AP]M)\s+([A-Z][a-z]{2})\s+(\d{1,2})(?:st|nd|rd|th)")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
H = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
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
HN = {**H, "Accept": "application/json",
      "Referer": "https://www.nseindia.com/market-data/top-gainers-losers"}


def now():
    return datetime.datetime.now(IST)


def hm():
    n = now()
    return (n.hour, n.minute)


def send(t):
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": CHAT_ID, "text": t[:4000]}, timeout=15)
    except Exception as e:
        print("telegram failed:", type(e).__name__)


# ---------- NSE ----------
def nse_session():
    s = requests.Session()
    s.get("https://www.nseindia.com", headers=HN, timeout=15)
    time.sleep(1)
    return s


def nse_get(s, p):
    r = s.get("https://www.nseindia.com/api/" + p, headers=HN, timeout=15)
    r.raise_for_status()
    return r.json()


def gainers(s):
    d = nse_get(s, "live-analysis-variations?index=gainers")
    g = d.get(GROUP) or d.get("NIFTY") or next(iter(d.values()))
    return g["data"][:TOP_N]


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
use_browser = False
last_html = ""


def fetch_with_browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(user_agent=UA, locale="en-IN", viewport={"width": 1366, "height": 900})
        pg = ctx.new_page()
        # skip images/fonts/media so the page settles faster
        pg.route("**/*", lambda route: route.abort()
                 if route.request.resource_type in ("image", "media", "font") else route.continue_())
        pg.goto(PROFILE, wait_until="domcontentloaded", timeout=60000)
        try:
            pg.wait_for_function("document.body && document.body.innerText.includes('Follow Post')",
                                 timeout=25000)
        except Exception:
            pg.wait_for_timeout(5000)
        html = pg.content()
        b.close()
    return html


def fetch_profile():
    global use_browser, last_html
    if not use_browser:
        try:
            r = requests.get(PROFILE, headers=BROWSER_H, timeout=20)
            print("plain request status:", r.status_code, "len:", len(r.text))
            last_html = r.text
            if r.status_code == 200 and parse_posts(r.text):
                return r.text
        except Exception as e:
            print("plain request failed:", type(e).__name__)
        use_browser = True
        print("switching to headless browser for Moneycontrol")
    last_html = fetch_with_browser()
    return last_html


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
        stock = ""
        for j in range(i - 1, max(i - 8, -1), -1):
            if lines[j] == "Follow" and j > 0:
                stock = lines[j - 1]
                break
        if not stock:
            continue
        body = []
        for x in lines[body_from:]:
            if x in ("Share", "Follow Post"):
                break
            body.append(x)
        post = {"stock": stock, "time": m.group(1), "date": f"{m.group(2)} {int(m.group(3))}",
                "text": " ".join(body)}
        k = (post["stock"], post["time"], post["date"], post["text"][:60])
        if k not in keys:
            keys.add(k)
            posts.append(post)
    return posts   # page order = newest first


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


def mcap_info(s, sym):
    """returns (market cap in Rs Cr, last price, % change) or None"""
    try:
        d = nse_get(s, "quote-equity?symbol=" + requests.utils.quote(sym))
        price = float(d["priceInfo"]["lastPrice"])
        pc = d["priceInfo"].get("pChange")
        shares = float(d["securityInfo"]["issuedSize"])
        return price * shares / 1e7, price, pc
    except Exception:
        return None


def order_msg(s, x):
    sym = x.get("symbol", "?")
    text = x.get("attchmntText", "") or ""
    m = VAL_RE.search(text)
    val = float(m.group(1).replace(",", "")) if m else None
    info = mcap_info(s, sym)
    lines = [f"🏗 ORDER WIN: {sym}", f"🕒 Filed: {x.get('an_dt', '?')}"]
    lines.append(f"💰 Order value: ₹{val:,.2f} Cr" if val else "💰 Order value: not in text (open the PDF)")
    if info:
        mc, price, pc = info
        lines.append(f"📊 Price now: {price} ({pc}% today) | Market cap: ₹{mc:,.0f} Cr")
        if val:
            pct = val / mc * 100
            tag = "🔥 BIG for its size" if pct >= 10 else ("👍 meaningful" if pct >= 3 else "😐 small vs market cap")
            lines.append(f"📐 Order = {pct:.1f}% of market cap  {tag}")
    lines.append(f"📝 {text[:350]}")
    if x.get("attchmntFile"):
        lines.append(f"📎 {x['attchmntFile']}")
    lines.append("⚠️ Check order size vs revenue, client and margins. Order value may include GST.")
    return sym, "\n".join(lines)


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
rows, started, bumper_sent, summary_done, arvind_ready = [], False, set(), False, False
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


def poll_arvind():
    global arvind_ready
    posts = parse_posts(fetch_profile())
    if not posts:
        if not arvind_ready:
            send("⚠️ Arvind watcher: no posts parsed.\n" + debug_info(last_html)[:700])
        arvind_ready = True
        return
    if not arvind_ready:
        p = posts[0]
        send(f"👤 Arvind151 latest comment\nStock: {p['stock']}\nTime: {p['time']} {p['date']}\n💬 {p['text'][:500]}")
        arvind_ready = True
        for q in posts:
            seen_posts.add((q["stock"], q["time"], q["date"], q["text"][:60]))
    else:
        for p in reversed(posts):
            k = (p["stock"], p["time"], p["date"], p["text"][:60])
            if k in seen_posts:
                continue
            seen_posts.add(k)
            send(f"👤 Arvind151 NEW comment\nStock: {p['stock']}\nTime: {p['time']} {p['date']}\n💬 {p['text'][:500]}")
    for p in posts:
        if p["date"] == today:
            arvind_today[p["stock"]] = p


def poll_nse():
    global rows, hot, current, started, summary_done
    s = nse_session()
    rows, hot = gainers(s), active_value(s)
    syms = {x["symbol"] for x in rows}
    for x in rows:
        last[x["symbol"]] = (x["ltp"], x["perChange"])

    def tag(x):
        return " 💰" if x["symbol"] in hot else ""

    if not started:
        lines = [f"{x['symbol']}  {x['ltp']}  (+{x['perChange']}%){tag(x)}" for x in rows]
        send(f"🟢 Top {TOP_N} Gainers ({GROUP}) {now():%H:%M}\n" + "\n".join(lines)
             + f"\n\n📈 {breadth(s)}\n💰 = also in top by traded value")
        for x in rows:
            seen_top[x["symbol"]] = (f"{now():%H:%M}", x["ltp"])
        current = syms
        started = True
    else:
        for x in rows:
            if x["symbol"] not in current:
                send(f"🆕 New in Top {TOP_N}: {x['symbol']}  {x['ltp']}  (+{x['perChange']}%){tag(x)} [{now():%H:%M}]")
                seen_top.setdefault(x["symbol"], (f"{now():%H:%M}", x["ltp"]))
        current = syms

    bumper_check()

    if hm() >= (15, 25) and started and not summary_done:
        out = ["📋 Evening summary"]
        for sym, (t, pr) in seen_top.items():
            l, pc = last.get(sym, ("?", "?"))
            out.append(f"{sym}: in at {t} @ {pr} → last {l} ({pc}%)")
        out.append(f"\n📈 {breadth(s)}")
        send("\n".join(out))
        summary_done = True


# ---------- main loop ----------
def main():
    global arvind_ready
    while True:
        market_over = hm() >= END_AT and not FORCE
        if market_over or time.time() - START > MAX_RUNTIME:
            send("⏹ Watch stopped (end time or job time limit reached).")
            break

        try:
            if not ORDERS_ONLY:
                poll_arvind()
        except Exception as e:
            print("arvind failed:", type(e).__name__, e)
            if not arvind_ready:
                arvind_ready = True
                send(f"⚠️ Arvind fetch failed: {type(e).__name__}\n{debug_info(last_html)[:600]}")
        if FORCE and last_html:
            with open("debug_moneycontrol.html", "w", encoding="utf-8") as f:
                f.write(last_html)

        try:
            poll_orders()
        except Exception as e:
            print("orders failed:", type(e).__name__, e)

        if not ORDERS_ONLY and (FORCE or hm() >= (9, 20)):
            try:
                poll_nse()
            except Exception as e:
                print("nse failed:", type(e).__name__, e)

        if FORCE:
            send("✅ Test cycle finished")
            break
        time.sleep(POLL)


main()
