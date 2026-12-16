"""The daily email to Karthik, sent each evening before the US market opens (about 7:30 pm IST)."""
import html as H
from datetime import timedelta

from . import config, db, mailer, state
from .timeutil import fmt_ist, market_day, parse


def money(x):
    return f"${x:,.2f}" if x is not None else "-"


def pct(x):
    return f"{x:+.2%}" if x is not None else "-"


def status_text():
    s = state.get(force=True)
    return (f"Portfolio value {money(s['equity'])} ({pct(s['total_return'])} since start), cash {money(s['cash'])}. "
            f"Open positions: {len(s['open'])}. Completed trades: {s['completed']}.")


def build(since=None):
    s = state.get(force=True)
    last = db.q1("SELECT sent_at FROM reports ORDER BY sent_at DESC LIMIT 1")
    since = since or (parse(last["sent_at"]) if last else db.now_utc() - timedelta(hours=24))
    since_iso = db.iso(since)
    bought = db.q("SELECT * FROM trades WHERE created_at>=? AND status!='failed' ORDER BY created_at", (since_iso,))
    sold = db.q("SELECT * FROM trades WHERE status='closed' AND exit_time>=? ORDER BY exit_time", (since_iso,))
    changes = db.q("SELECT * FROM rule_changes WHERE at>=? ORDER BY at", (since_iso,))
    emails = db.q("SELECT * FROM emails WHERE received_at>=? ORDER BY received_at", (since_iso,))
    yday_costs = s["costs"][0] if s["costs"] else None
    today = market_day()
    scan = db.kv_get(f"scan_stats:{today.isoformat()}") or {}
    plan = db.q("SELECT s.ticker, s.score, s.reason, n.headline FROM signals s JOIN news n ON n.id=s.news_id "
                "WHERE s.action='buy' AND s.decision IS NULL AND s.score>=? ORDER BY s.score DESC LIMIT 5",
                (s["rules"]["min_score"],))

    L = []
    L.append(f"Anchorline news-driven pilot: daily report for {today:%a %d %b %Y}")
    L.append(f"Portfolio value: {money(s['equity'])} ({pct(s['total_return'])} since the $100,000 start; "
             f"S&P 500 {pct(s['spy_return'])} over the same period). Cash: {money(s['cash'])}.")
    L.append(f"Completed trades so far: {s['completed']} of the 20 the committee needs. "
             f"Win rate: {s['win_rate']:.0%}." if s["win_rate"] is not None else
             f"Completed trades so far: {s['completed']} of the 20 the committee needs.")

    L.append("\n1) BOUGHT since the last report")
    if bought:
        for t in bought:
            L.append(f"- {t['ticker']}: {t['qty']:.0f} shares at ~{money(t['entry_price'])} on {fmt_ist(t['entry_time'] or t['created_at'])}.\n"
                     f"  Why: {t['reason']}\n  News: {t['news_headline']} ({t['source']}) {t['news_url']}")
    else:
        L.append("- Nothing bought.")

    L.append("\n2) SOLD / what happened to earlier trades")
    if sold:
        for t in sold:
            L.append(f"- {t['ticker']}: bought {money(t['entry_price'])}, sold {money(t['exit_price'])} -> "
                     f"{pct(t['return_pct'])} ({money(t['pnl'])}); S&P 500 {pct(t['spy_return_pct'])} over the same time. "
                     f"Why sold: {t['exit_reason']}. Learning: trust in '{t['source']}' "
                     f"{t['weight_before']:.2f} -> {t['weight_after']:.2f}.")
    else:
        L.append("- Nothing sold.")

    L.append("\n3) STILL OPEN")
    if s["open"]:
        for t in s["open"]:
            L.append(f"- {t['ticker']}: day {t.get('day_n') or '?'} of {s['rules']['max_hold_days']}, "
                     f"{pct(t.get('unrealized_plpc'))} so far, {t.get('weight', 0):.1%} of portfolio. "
                     f"Stop-loss {money(t['stop_price'])}, take-profit {money(t['tp_price'])}.")
    else:
        L.append("- No open positions.")

    L.append("\n4) TODAY")
    if s["rules"].get("trading_paused"):
        L.append("- Trading is paused on instruction; no new positions will be opened.")
    elif plan:
        L.append("- Pre-market candidates that clear the bar (final checks run at the open: price jump, cash, limits):")
        for p in plan:
            L.append(f"  * {p['ticker']} (score {p['score']:.2f}): {p['reason']}")
    else:
        best = scan.get("best")
        L.append(f"- Quiet so far: the system reviewed {scan.get('reviewed', 0)} news items this morning and none cleared "
                 f"the bar of {s['rules']['min_score']:.2f}"
                 + (f" (best was {best['ticker']} at {best['score']:.2f})." if best else ".")
                 + " It keeps scanning every 30 minutes during the session; no trade is better than a weak one.")

    if not bought and not sold:
        L.append("\nNothing was bought or sold since the last report"
                 + (" because no news item scored above the committee's bar." if s["completed"] or s["open"] else "."))

    L.append("\n5) INSTRUCTIONS AND EMAILS")
    if changes:
        for c in changes:
            L.append(f"- {fmt_ist(c['at'])}: {c['key']} changed {c['old_value']} -> {c['new_value']}")
    if emails:
        for e in emails:
            L.append(f"- Email from {e['sender']} '{e['subject']}': {e['action_taken']}")
    if not changes and not emails:
        L.append("- No new instructions.")
    L.append("Rules in force: max {:.0%} per stock, keep {:.0%} cash, sell by trading day {}, stop-loss {:.0%}, take-profit {:.0%}.".format(
        s["rules"]["max_position_pct"], s["rules"]["min_cash_buffer_pct"], s["rules"]["max_hold_days"],
        s["rules"]["stop_loss_pct"], s["rules"]["take_profit_pct"]))
    for n in s["rules"].get("policy_notes") or []:
        L.append(f"Standing instruction: {n}")

    L.append("\n6) COST OF RUNNING THE SYSTEM")
    if yday_costs:
        L.append(f"- {yday_costs['day']}: AI model {money(yday_costs['ai_model'])} ({yday_costs['calls']} calls), "
                 f"server {money(yday_costs['hosting'])}, total {money(yday_costs['total'])}. "
                 f"Pilot total so far: {money(s['total_cost'])}.")
    else:
        L.append("- No costs recorded yet.")
    if config.PUBLIC_URL:
        L.append(f"\nFull dashboard: {config.PUBLIC_URL}/karthik")
    L.append("\nPaper trading only. No real money. Not investment advice.")
    text = "\n".join(L)
    subject = (f"Anchorline pilot {today:%d %b}: {money(s['equity'])} ({pct(s['total_return'])}), "
               f"{len(bought)} bought, {len(sold)} sold")
    html = ("<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.5;max-width:760px'>"
            + "".join(f"<p style='margin:6px 0'>{H.escape(line).replace(chr(10), '<br>')}</p>" for line in L)
            + "</div>")
    return subject, text, html


def send_daily():
    day = market_day().isoformat()
    if db.q1("SELECT 1 FROM reports WHERE day=?", (day,)):
        return
    subject, text, html = build()
    to = [config.REPORT_TO] + list(db.get_rules().get("extra_report_recipients") or [])
    if mailer.send(to, subject, text, html):
        db.ex("INSERT OR REPLACE INTO reports(day, sent_at, subject, body_text) VALUES (?,?,?,?)",
              (day, db.iso(), subject, text))
