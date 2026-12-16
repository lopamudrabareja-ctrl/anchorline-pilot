"""Everything the dashboard and reports show, gathered in one place (cached for 60 seconds)."""
import time

from . import broker, config, db
from .timeutil import ET, market_day, parse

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
