"""News intake from three kinds of public source:
  benzinga       - Alpaca's built-in news feed (Benzinga newswire)
  sec_8k         - SEC EDGAR 8-K filings (the company's own legal disclosure of a material event)
  press_release  - company press releases from public wires (PR Newswire, GlobeNewswire)
Every item is stored with its URL so a reader can check the news behind each trade later.
"""
import html
import json
import os
import re
import time
from datetime import timedelta

import feedparser
import requests

from . import config, db
from .timeutil import parse

ROUNDUP_MAX_TICKERS = 3   # stories naming more tickers than this are market round-ups, not company news


def _store(item):
    """Insert if new. Returns True when the item was not seen before."""
    with db.conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO news(id, source, published_at, tickers, headline, summary, url, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (item["id"], item["source"], item["published_at"], json.dumps(item["tickers"]), item["headline"][:500],
             (item.get("summary") or "")[:4000], item["url"], db.iso()))
        return cur.rowcount > 0


def _clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


# ---------------- Benzinga via Alpaca ----------------
def fetch_benzinga(since):
    headers = {"APCA-API-KEY-ID": config.ALPACA_API_KEY, "APCA-API-SECRET-KEY": config.ALPACA_SECRET_KEY}
    params = {"start": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 50, "sort": "desc", "include_content": "false"}
    new, token, pages = 0, None, 0
    while pages < 8:
        if token:
            params["page_token"] = token
        r = requests.get(f"{config.ALPACA_DATA_URL}/v1beta1/news", headers=headers, params=params, timeout=30)
        r.raise_for_status()
        d = r.json()
        for n in d.get("news", []):
            syms = [s for s in n.get("symbols", []) if s.isalpha() or "." in s]
            if not syms or len(syms) > ROUNDUP_MAX_TICKERS:
                continue
            new += _store({"id": f"benzinga:{n['id']}", "source": "benzinga", "published_at": n["created_at"],
                           "tickers": syms, "headline": n.get("headline", ""),
                           "summary": _clean(n.get("summary", "")), "url": n.get("url") or ""})
        token, pages = d.get("next_page_token"), pages + 1
        if not token:
            break
    return new


# ---------------- SEC EDGAR 8-K ----------------
SEC_HEADERS = lambda: {"User-Agent": config.SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"}
INTERESTING_ITEMS = ("1.01", "2.01", "2.02", "7.01", "8.01", "1.02", "2.05", "2.06", "4.02", "5.02")


def _cik_map():
    path = os.path.join(config.DATA_DIR, "company_tickers.json")
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 86400:
        r = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS(), timeout=30)
        r.raise_for_status()
        with open(path, "w") as f:
            f.write(r.text)
    with open(path) as f:
        d = json.load(f)
    return {int(v["cik_str"]): v["ticker"] for v in d.values()}


def _exhibit_text(index_url, limit=3500):
    """Grab the press-release exhibit (EX-99.x) text from a filing, if there is one."""
    try:
        r = requests.get(index_url, headers=SEC_HEADERS(), timeout=20)
        r.raise_for_status()
        for row in r.text.split("<tr")[1:]:
            if "EX-99" in row:
                m = re.search(r'href="(/Archives/[^"]+\.htm)"', row)
                if m:
                    time.sleep(0.15)
                    doc = requests.get("https://www.sec.gov" + m.group(1), headers=SEC_HEADERS(), timeout=20)
                    return _clean(doc.text)[:limit]
    except Exception as e:
        db.log("news", f"8-K exhibit fetch failed {index_url}: {e}", "warn")
    return ""


def fetch_sec_8k(since, max_exhibits=20):
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
           "&start=0&count=100&output=atom")
    r = requests.get(url, headers=SEC_HEADERS(), timeout=30)
    r.raise_for_status()
    feed = feedparser.parse(r.text)
    ciks = _cik_map()
    new, exhibits = 0, 0
    for e in feed.entries:
        published = parse(e.get("updated") or e.get("published"))
        if published and published < since:
            continue
        m = re.search(r"\((\d{10})\)", e.get("title", ""))
        if not m:
            continue
        ticker = ciks.get(int(m.group(1)))
        if not ticker:
            continue  # not a listed company we can trade
        summary = _clean(e.get("summary", ""))
        items = re.findall(r"Item (\d\.\d\d)", summary)
        if not any(i in INTERESTING_ITEMS for i in items):
            continue
        item_id = f"sec_8k:{e.get('id', e.get('link'))}"
        if db.q1("SELECT 1 FROM news WHERE id=?", (item_id,)):
            continue
        body = ""
        if exhibits < max_exhibits:
            body = _exhibit_text(e.get("link", ""))
            exhibits += 1
            time.sleep(0.15)
        company = e.get("title", "").split(" - ", 1)[-1].split(" (")[0]
        new += _store({"id": item_id, "source": "sec_8k",
                       "published_at": db.iso(published) if published else db.iso(),
                       "tickers": [ticker], "headline": f"8-K filed by {company} ({ticker}): items {', '.join(items)}",
                       "summary": (summary + " | Exhibit: " + body)[:4000], "url": e.get("link", "")})
    return new


# ---------------- Press-release wires ----------------
TICKER_RE = re.compile(r"\((?:NYSE American|NYSE|NASDAQ|Nasdaq|NasdaqGS|NasdaqGM|NasdaqCM|NYSE MKT|AMEX)\s*:\s*"
                       r"([A-Z]{1,5}(?:\.[A-Z])?)\)", re.I)


def fetch_press(since):
    new = 0
    for url in config.PRESS_FEEDS:
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0 AnchorlinePilot"})
            r.raise_for_status()
            feed = feedparser.parse(r.content)
        except Exception as e:
            db.log("news", f"press feed failed {url}: {e}", "warn")
            continue
        for e in feed.entries:
            published = _rfc822(e)
            if published and published < since:
                continue
            text = _clean(e.get("title", "") + " " + e.get("summary", ""))
            tickers = sorted({t.upper() for t in TICKER_RE.findall(text)})
            if not tickers or len(tickers) > 2:
                continue
            new += _store({"id": f"press_release:{e.get('id', e.get('link'))}", "source": "press_release",
                           "published_at": db.iso(published) if published else db.iso(), "tickers": tickers,
                           "headline": _clean(e.get("title", "")), "summary": _clean(e.get("summary", ""))[:3000],
                           "url": e.get("link", "")})
    return new


def _rfc822(e):
    from datetime import datetime, timezone
    t = e.get("published_parsed")
    return datetime(*t[:6], tzinfo=timezone.utc) if t else None


def fetch_all(lookback_hours):
    since = db.now_utc() - timedelta(hours=lookback_hours)
    counts = {}
    for name, fn in (("benzinga", fetch_benzinga), ("sec_8k", fetch_sec_8k), ("press_release", fetch_press)):
        try:
            counts[name] = fn(since)
        except Exception as e:
            counts[name] = f"error: {e}"
            db.log("news", f"{name} fetch failed: {e}", "warn")
    db.log("news", f"fetched new items (lookback {lookback_hours}h): {counts}")
    return counts
