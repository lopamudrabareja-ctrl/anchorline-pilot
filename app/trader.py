"""The trading loop: scan news -> pick trades within the committee's limits -> manage exits -> learn."""
import json
import math
import uuid
from datetime import timedelta

from . import broker, config, db, news, signals
from .timeutil import ET, market_day, now_et, parse


# ---------------- helpers ----------------
def _day_stats_add(stats):
    key = f"scan_stats:{market_day().isoformat()}"
    agg = db.kv_get(key, {"scans": 0, "reviewed": 0, "buy": 0, "avoid": 0, "best": None})
    agg["scans"] += 1
    for k in ("reviewed", "buy", "avoid"):
        agg[k] += stats.get(k, 0)
    b = stats.get("best")
    if b and (not agg["best"] or b["score"] > agg["best"]["score"]):
        agg["best"] = b
    db.kv_set(key, agg)


def _decide(signal_id, decision, note):
    db.ex("UPDATE signals SET decision=?, decision_note=?, decided_at=? WHERE id=?",
          (decision, note, db.iso(), signal_id))


def _entry_day(trade):
    return parse(trade["entry_time"] or trade["created_at"]).astimezone(ET).date()


def in_pilot(day=None):
    day = day or market_day()
    return config.PILOT_START <= day <= config.PILOT_END


# ---------------- scanning ----------------
def scan(mode="intraday"):
    rules = db.get_rules()
    lookback = float(rules["news_max_age_hours"]) if mode in ("premarket", "catchup") else 2
    news.fetch_all(lookback)
    stats = signals.score_unscored(rules)
    _day_stats_add(stats)
    return stats


# ---------------- entries ----------------
def run_entries(window="intraday"):
    rules = db.get_rules()
    today = market_day()
    if rules.get("trading_paused"):
        db.log("entries", "Trading is paused by instruction; no new positions.")
        return
    if not in_pilot(today):
        db.log("entries", f"{today} is outside the pilot window ({config.PILOT_START} to {config.PILOT_END}); no new positions.")
        return
    if not broker.clock()["is_open"]:
        db.log("entries", "Market is closed; no orders placed.")
        return
    if today == config.PILOT_END and now_et().hour >= 13:
        db.log("entries", "Final pilot day after 1 pm ET: no new positions (everything is closed at 3:30 pm ET).")
        return

    acct = broker.account()
    equity, cash = acct["equity"], acct["cash"]
    pos = broker.positions()
    active = db.q("SELECT * FROM trades WHERE status IN ('pending','open')")
    held = set(pos) | {t["ticker"] for t in active}
    day_start = db.iso(now_et().replace(hour=0, minute=0, second=0, microsecond=0))
    entries_today = db.q1("SELECT COUNT(*) n FROM trades WHERE created_at>=? AND status!='failed'", (day_start,))["n"]
    cutoff = db.iso(db.now_utc() - timedelta(hours=float(rules["news_max_age_hours"])))

    # 1) Negative news on something we hold -> sell early.
    for s in db.q("SELECT s.* FROM signals s JOIN news n ON n.id=s.news_id WHERE s.action='avoid' "
                  "AND s.decision IS NULL AND n.published_at>=?", (cutoff,)):
        t = next((t for t in active if t["ticker"] == s["ticker"] and t["status"] == "open"), None)
        if t and s["confidence"] >= 0.6:
            close_trade(t, f"sold early: negative news ({s['event_type']}): {s['reason']}")
            _decide(s["id"], "sold_early", f"closed open position {t['id']}")
        else:
            _decide(s["id"], "noted", "negative news; we do not hold this stock")

    # 2) New positions, best ideas first, one per stock.
    cands = db.q("SELECT s.*, n.headline, n.url, n.published_at FROM signals s JOIN news n ON n.id=s.news_id "
                 "WHERE s.action='buy' AND s.decision IS NULL AND n.published_at>=? ORDER BY s.score DESC", (cutoff,))
    seen = set()
    spy = None
    for s in cands:
        t = s["ticker"]

        def skip(why):
            _decide(s["id"], "skipped", why)

        if t in seen:
            skip("a stronger signal for this stock was already considered")
            continue
        seen.add(t)
        if s["score"] < rules["min_score"]:
            skip(f"score {s['score']:.2f} below the bar of {rules['min_score']:.2f}")
            continue
        if t in rules.get("excluded_tickers", []):
            skip("stock excluded by instruction")
            continue
        if s["source"] in rules.get("blocked_sources", []):
            skip("source blocked by instruction")
            continue
        if t in held:
            skip("already holding this stock")
            continue
        if entries_today >= rules["max_new_trades_per_day"]:
            skip("daily limit on new trades reached")
            continue
        if len(held) >= rules["max_open_positions"]:
            skip("maximum number of open positions reached")
            continue
        ok, why = broker.asset_ok(t)
        if not ok:
            skip(why)
            continue
        snap = broker.snapshots([t]).get(t) or {}
        px, prev = snap.get("price"), snap.get("prev_close")
        if not px:
            skip("no live price")
            continue
        if px < rules["min_price"]:
            skip(f"price ${px:.2f} below minimum ${rules['min_price']:.2f}")
            continue
        if prev and px / prev - 1 > rules["max_gap_pct"]:
            skip(f"already up {100 * (px / prev - 1):.1f}% since yesterday's close: the news looks priced in")
            continue
        target_value = min(rules["target_position_pct"], rules["max_position_pct"] * 0.95) * equity
        spare = cash - rules["min_cash_buffer_pct"] * equity
        value = min(target_value, spare)
        qty = broker.floor_qty(value, px * 1.01)  # 1% slack for price moving before the fill
        if qty < 1 or qty * px < 250:
            skip(f"not enough spare cash (keeping {rules['min_cash_buffer_pct']:.0%} of the portfolio in cash)")
            continue
        tp, sl = px * (1 + rules["take_profit_pct"]), px * (1 - rules["stop_loss_pct"])
        cid = f"AL-{today:%m%d}-{t}-{uuid.uuid4().hex[:6]}"
        reason = (f"{s['event_type']}: {s['reason']} | Trade score {s['score']:.2f} = AI confidence "
                  f"{s['confidence']:.2f} x trust in source '{s['source']}' {s['source_weight']:.2f}. "
                  f"Size {qty} sh (~{qty * px / equity:.1%} of portfolio); stop-loss ${sl:.2f}, "
                  f"take-profit ${tp:.2f}; must sell by day {rules['max_hold_days']}.")
        if spy is None:
            spy = broker.price("SPY")
        if config.DRY_RUN:
            db.log("entries", f"[DRY RUN] would buy {qty} {t} @~{px:.2f}: {reason}")
            _decide(s["id"], "dry_run", reason)
            continue
        try:
            order = broker.buy_bracket(t, qty, tp, sl, cid)
        except Exception as e:
            skip(f"broker rejected the order: {e}")
            db.log("entries", f"order for {t} rejected: {e}", "warn")
            continue
        db.ex("INSERT INTO trades(id, ticker, source, news_id, news_url, news_headline, news_published_at, "
              "event_type, reason, confidence, source_weight, score, qty, entry_order_id, entry_price, stop_price, "
              "tp_price, spy_entry, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (cid, t, s["source"], s["news_id"], s["url"], s["headline"], s["published_at"], s["event_type"],
               reason, s["confidence"], s["source_weight"], s["score"], qty, str(order.id), px, sl, tp, spy,
               "pending", db.iso()))
        _decide(s["id"], "traded", cid)
        db.log("entries", f"BUY {qty} {t} @~{px:.2f} ({cid})")
        cash -= qty * px
        entries_today += 1
        held.add(t)


# ---------------- exits ----------------
def close_trade(trade, why):
    db.ex("UPDATE trades SET planned_exit_reason=? WHERE id=?", (why, trade["id"]))
    if config.DRY_RUN:
        db.log("exits", f"[DRY RUN] would sell {trade['ticker']}: {why}")
        return
    try:
        if trade["status"] == "pending":
            broker.cancel_open_orders(trade["ticker"])
        else:
            broker.close_symbol(trade["ticker"])
        db.log("exits", f"SELL {trade['ticker']}: {why}")
    except Exception as e:
        db.log("exits", f"could not close {trade['ticker']}: {e}", "error")


def run_forced_exits():
    rules = db.get_rules()
    today = market_day()
    if not broker.is_trading_day(today):
        return
    final_day = today >= config.PILOT_END
    for t in db.q("SELECT * FROM trades WHERE status IN ('pending','open')"):
        held = broker.trading_days_held(_entry_day(t), today)
        if final_day:
            close_trade(t, "pilot's final day: closed so every trade is completed inside the test window")
        elif held >= rules["max_hold_days"]:
            close_trade(t, f"time limit: trading day {held} of {rules['max_hold_days']} (rule: sell within three trading days)")


def close_all(why):
    for t in db.q("SELECT * FROM trades WHERE status IN ('pending','open')"):
        close_trade(t, why)


def enforce_concentration():
    """If a stock grows above the per-stock limit (or the limit is lowered), sell enough to get back under it."""
    rules = db.get_rules()
    acct = broker.account()
    equity = acct["equity"]
    for sym, p in broker.positions().items():
        weight = p["market_value"] / equity if equity else 0
        if weight <= rules["max_position_pct"]:
            continue
        target = min(rules["target_position_pct"], rules["max_position_pct"] * 0.9) * equity
        sell = int(math.ceil((p["market_value"] - target) / p["price"]))
        keep = int(p["qty"]) - sell
        trade = db.q1("SELECT * FROM trades WHERE ticker=? AND status='open'", (sym,))
        db.log("risk", f"{sym} is {weight:.1%} of the portfolio (limit {rules['max_position_pct']:.0%}): selling {sell} shares")
        if config.DRY_RUN:
            continue
        try:
            if keep <= 0:
                broker.close_symbol(sym)
            else:
                broker.close_symbol(sym, qty=sell)
                if trade:
                    broker.protect(sym, keep, trade["tp_price"], trade["stop_price"])
        except Exception as e:
            db.log("risk", f"trim of {sym} failed: {e}", "error")


# ---------------- reconcile + learn ----------------
def _learn(trade, excess):
    before = db.source_weight(trade["source"])
    col = "wins" if excess > 0 else "losses"
    db.ex(f"UPDATE source_stats SET {col}={col}+1, trades=trades+1, updated_at=? WHERE source=?",
          (db.iso(), trade["source"]))
    after = db.source_weight(trade["source"])
    db.log("learning", f"{trade['source']} trust {before:.2f} -> {after:.2f} after {trade['ticker']} "
                       f"({'beat' if excess > 0 else 'lagged'} the S&P 500 by {abs(excess):.2%})")
    return before, after


def reconcile():
    if config.DRY_RUN:
        return
    # 'open' is included so that an order first seen partly filled gets its final share count and price.
    for t in db.q("SELECT * FROM trades WHERE status IN ('pending','open')"):
        o = broker.order_by_client_id(t["id"])
        if not o:
            continue
        st = str(getattr(o.status, "value", o.status)).lower()
        if o.filled_qty and float(o.filled_qty) > 0 and st in ("filled", "partially_filled"):
            db.ex("UPDATE trades SET status='open', qty=?, entry_price=?, entry_time=? WHERE id=?",
                  (float(o.filled_qty), float(o.filled_avg_price), db.iso(o.filled_at), t["id"]))
        elif t["status"] == "pending" and st in ("canceled", "expired", "rejected"):
            db.ex("UPDATE trades SET status='failed', exit_reason=? WHERE id=?", (f"entry order {st}", t["id"]))
    pos = broker.positions()
    spy = None
    for t in db.q("SELECT * FROM trades WHERE status='open'"):
        if t["ticker"] in pos:
            continue
        fills = broker.sell_fills_since(t["ticker"], parse(t["entry_time"]) - timedelta(minutes=1))
        if not fills:
            continue
        spy = spy or broker.price("SPY")
        ret = fills["avg_price"] / t["entry_price"] - 1
        spy_ret = (spy / t["spy_entry"] - 1) if spy and t["spy_entry"] else 0.0
        excess = ret - spy_ret
        before, after = _learn(t, excess)
        db.ex("UPDATE trades SET status='closed', exit_price=?, exit_time=?, exit_reason=?, pnl=?, return_pct=?, "
              "spy_return_pct=?, excess_pct=?, weight_before=?, weight_after=? WHERE id=?",
              (fills["avg_price"], db.iso(fills["filled_at"]), t["planned_exit_reason"] or fills["how"],
               (fills["avg_price"] - t["entry_price"]) * t["qty"], ret, spy_ret, excess, before, after, t["id"]))
        db.log("reconcile", f"CLOSED {t['ticker']} {ret:+.2%} (S&P {spy_ret:+.2%}) - {t['planned_exit_reason'] or fills['how']}")


def snapshot():
    try:
        a = broker.account()
        spy = broker.price("SPY")
        db.ex("INSERT INTO snapshots(at, equity, cash, positions_value, spy) VALUES (?,?,?,?,?)",
              (db.iso(), a["equity"], a["cash"], a["equity"] - a["cash"], spy))
        if not db.kv_get("spy_start") and spy:
            db.kv_set("spy_start", spy)
    except Exception as e:
        db.log("snapshot", f"failed: {e}", "warn")


def end_of_day():
    reconcile()
    snapshot()
    day = market_day().isoformat()
    if not db.kv_get(f"hosting_cost:{day}"):
        db.record_cost("hosting", config.HOSTING_COST_PER_DAY, detail="server for the day")
        db.kv_set(f"hosting_cost:{day}", True)
