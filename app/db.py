"""SQLite storage: the journal of every news item, decision, trade, email, rule change and cost."""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    id TEXT PRIMARY KEY, source TEXT, published_at TEXT, tickers TEXT, headline TEXT,
    summary TEXT, url TEXT, fetched_at TEXT, scored INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, news_id TEXT, ticker TEXT, source TEXT, action TEXT,
    event_type TEXT, confidence REAL, source_weight REAL, score REAL, reason TEXT,
    created_at TEXT, decision TEXT, decision_note TEXT, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY, ticker TEXT, source TEXT, news_id TEXT, news_url TEXT, news_headline TEXT,
    news_published_at TEXT, event_type TEXT, reason TEXT, confidence REAL, source_weight REAL, score REAL,
    qty REAL, entry_order_id TEXT, entry_time TEXT, entry_price REAL, stop_price REAL, tp_price REAL,
    spy_entry REAL, status TEXT, planned_exit_reason TEXT, exit_time TEXT, exit_price REAL,
    exit_reason TEXT, pnl REAL, return_pct REAL, spy_return_pct REAL, excess_pct REAL,
    weight_before REAL, weight_after REAL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS source_stats (
    source TEXT PRIMARY KEY, wins REAL, losses REAL, trades INTEGER DEFAULT 0, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS rules (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS rule_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, key TEXT, old_value TEXT, new_value TEXT,
    email_id TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY, received_at TEXT, sender TEXT, subject TEXT, body TEXT,
    trusted INTEGER, verification TEXT, intent TEXT, action_taken TEXT, replied INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS snapshots (at TEXT, equity REAL, cash REAL, positions_value REAL, spy REAL);
CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, day TEXT, category TEXT, usd REAL,
    tokens_in INTEGER, tokens_out INTEGER, detail TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, level TEXT, kind TEXT, message TEXT
);
CREATE TABLE IF NOT EXISTS reports (day TEXT PRIMARY KEY, sent_at TEXT, subject TEXT, body_text TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now_utc()).astimezone(timezone.utc).isoformat(timespec="seconds")


def _path():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    return os.path.join(config.DATA_DIR, "anchorline.db")


@contextmanager
def conn():
    c = sqlite3.connect(_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)


def q(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql, args=()):
    with conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def log(kind, message, level="info"):
    print(f"[{level}] {kind}: {message}", flush=True)
    try:
        ex("INSERT INTO events(at, level, kind, message) VALUES (?,?,?,?)", (iso(), level, kind, str(message)[:4000]))
    except Exception as e:  # never let logging break a job
        print("log failed", e)


def kv_get(key, default=None):
    r = q1("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(r["value"]) if r else default


def kv_set(key, value):
    ex("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       (key, json.dumps(value)))


# ---------- rules ----------
def get_rules():
    rules = dict(config.DEFAULT_RULES)
    for r in q("SELECT key, value FROM rules"):
        rules[r["key"]] = json.loads(r["value"])
    return rules


def set_rule(key, value, email_id=None, note=""):
    old = get_rules().get(key)
    ex("INSERT INTO rules(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       (key, json.dumps(value)))
    ex("INSERT INTO rule_changes(at, key, old_value, new_value, email_id, note) VALUES (?,?,?,?,?,?)",
       (iso(), key, json.dumps(old), json.dumps(value), email_id, note))


# ---------- source trust ----------
def source_weight(source):
    r = q1("SELECT wins, losses FROM source_stats WHERE source=?", (source,))
    if not r:
        w, l = config.SOURCE_PRIORS.get(source, config.DEFAULT_PRIOR)
        ex("INSERT OR IGNORE INTO source_stats(source, wins, losses, trades, updated_at) VALUES (?,?,?,0,?)",
           (source, w, l, iso()))
    else:
        w, l = r["wins"], r["losses"]
    return round(2 * w / (w + l), 3)


def record_cost(category, usd, tokens_in=0, tokens_out=0, detail=""):
    from .timeutil import market_day
    ex("INSERT INTO costs(at, day, category, usd, tokens_in, tokens_out, detail) VALUES (?,?,?,?,?,?,?)",
       (iso(), market_day().isoformat(), category, usd, tokens_in, tokens_out, detail[:500]))
