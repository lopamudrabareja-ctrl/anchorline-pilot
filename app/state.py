"""Everything the dashboard and reports show, gathered in one place (cached for 60 seconds)."""
import time
from datetime import datetime, timezone

from . import broker, config, db
from .timeutil import ET, market_day, now_et, parse

_cache = {"at": 0, "data": None}


def _live():
    try:
        acct = broker.account()
        pos = broker.positions()
        return acct, pos, True
    except Exception as e:
        snap = db.q1("SELECT * FROM snapshots ORDER BY at DESC LIMIT 1")
        acct = {"equity": snap["equity"] if snap else config.STARTING_CAPITAL,
                "cash": snap["cash"] if snap else config.STARTING_CAPITAL,
                "last_equity": snap["equity"] if snap else config.STARTING_CAPITAL}
        return acct, {}, False


def get(force=False):
    if not force and _cache["data"] and time.time() - _cache["at"] < 60:
        return _cache["data"]
    acct, pos, live = _live()
    rules = db.get_rules()
    equity = acct["equity"]
    trades = db.q("SELECT * FROM trades WHERE status!='failed' ORDER BY created_at DESC")
    closed = [t for t in trades if t["status"] == "closed"]
    open_ = [t for t in trades if t["status"] in ("open", "pending")]
    today = market_day()
    for t in open_:
        p = pos.get(t["ticker"], {})
        t["price"] = p.get("price")
        t["market_value"] = p.get("market_value")
        t["unrealized_pl"] = p.get("unrealized_pl")
        t["unrealized_plpc"] = p.get("unrealized_plpc")
        t["weight"] = (p.get("market_value") or 0) / equity if equity else 0
        try:
            t["day_n"] = broker.trading_days_held(parse(t["entry_time"] or t["created_at"]).astimezone(ET).date(), today)
        except Exception:
            t["day_n"] = None
    wins = [t for t in closed if (t["return_pct"] or 0) > 0]
    snaps = db.q("SELECT at, equity, spy FROM snapshots ORDER BY at")
    if len(snaps) > 400:
        step = len(snaps) // 400 + 1
        snaps = snaps[::step] + [snaps[-1]]
    spy_start = db.kv_get("spy_start")
    spy_now = snaps[-1]["spy"] if snaps else None
    costs = db.q("SELECT day, category, SUM(usd) usd, SUM(tokens_in) tin, SUM(tokens_out) tout, COUNT(*) calls "
                 "FROM costs GROUP BY day, category ORDER BY day DESC")
    by_day = {}
    for c in costs:
        d = by_day.setdefault(c["day"], {"day": c["day"], "ai_model": 0.0, "hosting": 0.0, "calls": 0, "tokens": 0})
        d[c["category"]] = d.get(c["category"], 0) + (c["usd"] or 0)
        if c["category"] == "ai_model":
            d["calls"] += c["calls"]
            d["tokens"] += (c["tin"] or 0) + (c["tout"] or 0)
    for d in by_day.values():
        d["total"] = d["ai_model"] + d["hosting"]
    data = {
        "live": live, "equity": equity, "cash": acct["cash"], "invested": equity - acct["cash"],
        "day_change": equity - acct.get("last_equity", equity),
        "total_return": equity / config.STARTING_CAPITAL - 1, "pnl": equity - config.STARTING_CAPITAL,
        "spy_return": (spy_now / spy_start - 1) if spy_now and spy_start else None,
        "open": open_, "closed": closed, "trades": trades,
        "completed": len(closed), "win_rate": len(wins) / len(closed) if closed else None,
        "realized": sum(t["pnl"] or 0 for t in closed),
        "best": max(closed, key=lambda t: t["return_pct"] or 0) if closed else None,
        "worst": min(closed, key=lambda t: t["return_pct"] or 0) if closed else None,
        "snaps": snaps, "costs": sorted(by_day.values(), key=lambda d: d["day"], reverse=True),
        "total_cost": sum(d["total"] for d in by_day.values()),
        "sources": db.q("SELECT * FROM source_stats ORDER BY source"),
        "rules": rules, "rule_changes": db.q("SELECT * FROM rule_changes ORDER BY at DESC"),
        "emails": db.q("SELECT * FROM emails ORDER BY received_at DESC LIMIT 50"),
        "events": db.q("SELECT * FROM events ORDER BY id DESC LIMIT 80"),
        "skipped": db.q("SELECT s.*, n.headline, n.url FROM signals s JOIN news n ON n.id=s.news_id "
                        "WHERE s.action='buy' AND s.decision IN ('skipped','dry_run') ORDER BY s.id DESC LIMIT 40"),
        "news_count": db.q1("SELECT COUNT(*) n FROM news")["n"],
        "pilot": {"start": config.PILOT_START, "end": config.PILOT_END, "target_trades": 20},
    }
    for s in data["sources"]:
        s["weight"] = round(2 * s["wins"] / (s["wins"] + s["losses"]), 2)
    _cache.update(at=time.time(), data=data)
    return data


# ---------- extra read-only figures for the dashboard pages ----------
_slow = {}

SKIP_LABELS = (  # start of the stored reason -> short label, so reasons that differ only in numbers group together
    ("score ", "score below the bar"), ("a stronger signal", "stronger idea for the same stock"),
    ("stock excluded", "stock excluded by instruction"), ("source blocked", "source blocked by instruction"),
    ("already holding", "already holding the stock"), ("daily limit", "daily trade limit reached"),
    ("maximum number", "maximum positions open"), ("no live price", "no live price"),
    ("price $", "share price too low"), ("already up", "price had already jumped"),
    ("not enough spare cash", "keeping the cash buffer"), ("not suitable", "stock not suitable to trade"),
    ("asset lookup", "stock not found at the broker"), ("broker rejected", "broker rejected the order"),
)
ERROR_LABELS = {"signals": "AI service busy", "news": "news feed unreachable", "email": "email problem",
                "inbox": "inbox check failed", "exits": "sale could not be placed", "risk": "position trim failed"}


def _remember(key, seconds, fn):
    """Cache a broker lookup; None means 'could not check'."""
    at, val = _slow.get(key, (0, None))
    if time.time() - at > seconds:
        try:
            val = fn()
        except Exception:
            val = None
        _slow[key] = (time.time(), val)
    return val


def _margin_off():
    c = broker.trading().get_account_configurations()
    return bool(c.no_shorting) and float(c.max_margin_multiplier) <= 1


def _checks(s):
    """The committee's rules against live figures. ok: True / False / None (could not check)."""
    r, equity, live = s["rules"], s["equity"], s["live"]
    held = [t for t in s["open"] if t["status"] == "open"]
    big = max(held, key=lambda t: t["weight"], default=None)
    cash = s["cash"] / equity if equity else 0
    days = [t["day_n"] for t in held]
    day = max(days, default=0) if None not in days else None
    linked = sum(1 for t in s["trades"] if t["news_url"])
    margin = _remember("margin", 300, _margin_off)
    return [
        {"label": "Largest position", "value": f"{big['ticker']} {big['weight']:.1%}" if big else "none open",
         "limit": f"limit {r['max_position_pct']:.0%}",
         "ok": (not big or big["weight"] <= r["max_position_pct"]) if live else None},
        {"label": "Cash kept back", "value": f"{cash:.1%}", "limit": f"minimum {r['min_cash_buffer_pct']:.0%}",
         "ok": cash >= r["min_cash_buffer_pct"] if live else None},
        {"label": "Oldest open position", "value": "none open" if not held else f"day {day}" if day else "unknown",
         "limit": f"sell by day {r['max_hold_days']}", "ok": None if day is None else day <= r["max_hold_days"]},
        {"label": "Trades linked to a news story", "value": f"{linked} of {len(s['trades'])}", "limit": "every trade",
         "ok": linked == len(s["trades"])},
        {"label": "No borrowing, no short selling",
         "value": {True: "both off", False: "check the account", None: "could not check"}[margin],
         "limit": "margin 1x", "ok": margin},
    ]


def _funnel(since):
    def n(sql):
        return db.q1(sql, (since,))["n"]

    reasons = {}
    for d in db.q("SELECT decision_note FROM signals WHERE action='buy' AND decision='skipped' AND decided_at>=?", (since,)):
        note = d["decision_note"] or ""
        label = next((lab for start, lab in SKIP_LABELS if note.startswith(start)), note[:60] or "other")
        reasons[label] = reasons.get(label, 0) + 1
    return {"read": n("SELECT COUNT(*) n FROM news WHERE fetched_at>=?"),
            "scored": n("SELECT COUNT(*) n FROM news WHERE fetched_at>=? AND scored=1"),
            "ideas": n("SELECT COUNT(*) n FROM signals WHERE action='buy' AND created_at>=?"),
            "bought": n("SELECT COUNT(*) n FROM trades WHERE status!='failed' AND created_at>=?"),
            "skipped": sum(reasons.values()),
            "reasons": sorted(reasons.items(), key=lambda kv: -kv[1])[:3]}


def extras(s):
    since = db.iso(now_et().replace(hour=0, minute=0, second=0, microsecond=0))
    errors = {}
    for e in db.q("SELECT kind, COUNT(*) n FROM events WHERE level='error' AND at>=? GROUP BY kind", (since,)):
        label = ERROR_LABELS.get(e["kind"], "job problem")
        errors[label] = errors.get(label, 0) + e["n"]
    return {"checks": _checks(s), "funnel": _funnel(since), "market": _remember("clock", 60, broker.clock),
            "updated": datetime.fromtimestamp(_cache["at"], timezone.utc),
            "errors": errors, "error_count": sum(errors.values()),
            "emails": db.q("SELECT * FROM emails WHERE trusted=1 ORDER BY received_at DESC LIMIT 50"),
            "ignored_count": db.q1("SELECT COUNT(*) n FROM emails WHERE trusted=0")["n"],
            "ignored": db.q("SELECT received_at, sender, subject FROM emails WHERE trusted=0 ORDER BY received_at DESC LIMIT 20")}
