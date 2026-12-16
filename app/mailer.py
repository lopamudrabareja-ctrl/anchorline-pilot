"""Email: send reports (SMTP) and read the inbox (IMAP). Only the authorised address can change the rules."""
import email
import imaplib
import json
import re
import smtplib
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr, parsedate_to_datetime

import requests

from . import config, db, llm


def relay(action, **payload):
    r = requests.post(config.EMAIL_RELAY_URL, json={"secret": config.EMAIL_RELAY_SECRET, "action": action, **payload},
                      timeout=60)
    r.raise_for_status()
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(f"email relay error: {d.get('error')}")
    return d


def send(to, subject, text, html=None, in_reply_to=None, gmail_id=None):
    to_str = ", ".join(to) if isinstance(to, (list, tuple)) else to
    if config.EMAIL_RELAY_URL:
        if gmail_id:
            relay("reply", gmail_id=gmail_id, text=text)
        else:
            relay("send", to=to_str, subject=subject, text=text, html=html or "")
        db.log("email", f"sent '{subject}' to {to_str} (via Gmail relay)")
        return True
    if not (config.EMAIL_ADDRESS and config.EMAIL_PASSWORD):
        db.log("email", f"email not configured; would send '{subject}' to {to}", "warn")
        return False
    msg = EmailMessage()
    msg["From"] = f"Anchorline Pilot <{config.EMAIL_ADDRESS}>"
    msg["To"] = ", ".join(to) if isinstance(to, (list, tuple)) else to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=config.EMAIL_ADDRESS.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(config.EMAIL_ADDRESS, config.EMAIL_PASSWORD)
        s.send_message(msg)
    db.log("email", f"sent '{subject}' to {msg['To']}")
    return True


def _dec(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:
        return v or ""


def _body(msg):
    if msg.is_multipart():
        plain = html = None
        for part in msg.walk():
            if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if part.get_content_type() == "text/plain" and plain is None:
                plain = text
            elif part.get_content_type() == "text/html" and html is None:
                html = text
        text = plain or re.sub(r"<[^>]+>", " ", html or "")
    else:
        payload = msg.get_payload(decode=True) or b""
        text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
        if msg.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", text)
    return text


def _strip_quotes(text):
    text = re.split(r"\n(?:On .{5,200}wrote:|-{2,} ?Original Message|From: .{3,200}\nSent:)", text or "")[0]
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:6000]


def _verify(auth, sender):
    """Is this really from an authorised address? Check the address and the receiving server's DKIM/SPF/DMARC verdict."""
    if sender not in config.AUTHORISED_SENDERS:
        return False, "sender is not the authorised address"
    auth = (auth or "").lower()
    domain = sender.split("@")[-1]
    if not auth:
        return True, "address matches (no authentication header available to check)"
    if "dmarc=fail" in auth or ("spf=fail" in auth and "dkim=pass" not in auth):
        return False, "address matches but the email failed authentication (possible spoof)"
    if "dmarc=pass" in auth or ("dkim=pass" in auth and domain in auth) or "spf=pass" in auth:
        return True, "address matches and email passed authentication"
    return True, "address matches (authentication inconclusive)"


def _fetch_imap():
    out = []
    m = imaplib.IMAP4_SSL(config.IMAP_HOST)
    m.login(config.EMAIL_ADDRESS, config.EMAIL_PASSWORD)
    m.select("INBOX")
    typ, data = m.search(None, "UNSEEN")
    for num in (data[0].split() if data and data[0] else []):
        typ, raw = m.fetch(num, "(RFC822)")  # marks the message as read
        msg = email.message_from_bytes(raw[0][1])
        try:
            received = db.iso(parsedate_to_datetime(msg.get("Date")))
        except Exception:
            received = db.iso()
        out.append({"id": msg.get("Message-ID") or f"imap-{num.decode()}", "gmail_id": None,
                    "from": msg.get("From", ""), "subject": _dec(msg.get("Subject")), "date": received,
                    "body": _body(msg), "auth": " ".join(msg.get_all("Authentication-Results") or [])})
    m.logout()
    return out


def _fetch_relay():
    d = relay("fetch")
    return d.get("messages", []), bool(d.get("ack"))  # ack: the script waits for "mark_read" (see email_relay.gs)


RULES_SYSTEM = """You turn an email from Anchorline Capital's investment head (Karthik) into structured changes
to an automated paper-trading pilot. Current rules (JSON) and what each key means are given. Fractions mean
percent/100 (10% = 0.10). Return JSON only:
{"intent": "rule_change" | "question" | "other",
 "changes": {"<rule_key>": <new value>, ...},
 "policy_notes_add": ["standing instruction the stock-picking AI must follow, in plain words", ...],
 "actions": ["close_all_now" | "pause_trading" | "resume_trading"],
 "summary": "one or two sentences: what changes and from when",
 "answer": "if intent is question: a short helpful answer using the status provided, else empty"}
Use "changes" for anything that maps to a rule key. Use "policy_notes_add" for instructions that do not map to a
key (e.g. sectors to avoid, kinds of news to prefer). Use excluded_tickers / blocked_sources lists for stocks or
sources to avoid (give the FULL new list). Do not invent changes that were not asked for."""

RULE_DOCS = {
    "max_position_pct": "max size of one stock as a fraction of the portfolio",
    "target_position_pct": "normal size of a new position",
    "min_cash_buffer_pct": "cash that must always be kept",
    "max_hold_days": "sell by the close of this trading day (entry day = 1)",
    "max_new_trades_per_day": "cap on new positions per day",
    "max_open_positions": "cap on positions held at once",
    "min_score": "minimum (AI confidence x source trust) to trade; 0.6 default",
    "stop_loss_pct": "sell if a stock falls this much from entry",
    "take_profit_pct": "sell if a stock rises this much from entry",
    "max_gap_pct": "skip a stock that already jumped this much since yesterday",
    "min_price": "minimum share price in USD",
    "news_max_age_hours": "ignore news older than this",
    "excluded_tickers": "stocks never to buy",
    "blocked_sources": "news sources to ignore: benzinga, sec_8k, press_release",
    "extra_report_recipients": "additional addresses for the daily report",
}


def _apply(parsed, email_id):
    from . import trader
    applied, refused = [], []
    for key, val in (parsed.get("changes") or {}).items():
        if key not in config.DEFAULT_RULES or key in ("policy_notes", "trading_paused"):
            refused.append(f"{key}: not a setting this system has")
            continue
        if key in config.RULE_LIMITS:
            lo, hi = config.RULE_LIMITS[key]
            try:
                val = float(val)
            except Exception:
                refused.append(f"{key}: could not read a number from '{val}'")
                continue
            if key in ("max_hold_days", "max_new_trades_per_day", "max_open_positions"):
                val = int(round(val))
            if not lo <= val <= hi:
                why = ("the account must never run out of cash" if key == "min_cash_buffer_pct"
                       else "a single bad decision must not be able to wipe out the portfolio" if key == "max_position_pct"
                       else f"the safe range for this setting is {lo} to {hi}")
                refused.append(f"{key} = {val}: refused because {why}")
                continue
        elif isinstance(config.DEFAULT_RULES[key], list):
            val = [str(v).upper() if key == "excluded_tickers" else str(v) for v in (val if isinstance(val, list) else [val])]
        db.set_rule(key, val, email_id, parsed.get("summary", ""))
        applied.append(f"{key} = {val}")
    notes = [n for n in (parsed.get("policy_notes_add") or []) if n]
    if notes:
        db.set_rule("policy_notes", db.get_rules()["policy_notes"] + notes, email_id, parsed.get("summary", ""))
        applied += [f"standing instruction: {n}" for n in notes]
    for a in parsed.get("actions") or []:
        if a == "pause_trading":
            db.set_rule("trading_paused", True, email_id); applied.append("trading paused")
        elif a == "resume_trading":
            db.set_rule("trading_paused", False, email_id); applied.append("trading resumed")
        elif a == "close_all_now":
            trader.close_all("closed on instruction from the investment head"); applied.append("all positions closed")
    return applied, refused


def process_inbox():
    """Store new mail first, then mark it read, then act on it, so a failure at any step loses nothing."""
    try:
        _store_new_mail()
    finally:
        _handle_waiting()


def _store_new_mail():
    ack = False
    if config.EMAIL_RELAY_URL:
        msgs, ack = _fetch_relay()
    elif config.EMAIL_ADDRESS and config.EMAIL_PASSWORD:
        msgs = _fetch_imap()
    else:
        return
    for mm in msgs:
        mid = mm["id"]
        sender = parseaddr(mm.get("from", ""))[1].lower()
        if db.q1("SELECT 1 FROM emails WHERE id=?", (mid,)) or (config.EMAIL_ADDRESS and sender == config.EMAIL_ADDRESS.lower()):
            continue
        subject, body = mm.get("subject", ""), _strip_quotes(mm.get("body", ""))
        trusted, verification = _verify(mm.get("auth"), sender)
        if mm.get("gmail_id"):
            db.kv_set(f"gmail_id:{mid}", mm["gmail_id"])
        db.ex("INSERT INTO emails(id, received_at, sender, subject, body, trusted, verification) VALUES (?,?,?,?,?,?,?)",
              (mid, mm.get("date") or db.iso(), sender, subject, body, int(trusted), verification))
        if not trusted:
            db.ex("UPDATE emails SET intent='ignored', action_taken=? WHERE id=?",
                  (f"No action: {verification}. Only {', '.join(config.AUTHORISED_SENDERS)} can change the pilot.", mid))
            db.log("email", f"ignored email from {sender}: {subject} ({verification})", "warn")
    if ack and msgs:
        relay("mark_read", gmail_ids=[mm["gmail_id"] for mm in msgs])


def _handle_waiting():
    """Act on stored instructions, oldest first. If one must wait for the AI, later ones wait too, to keep their order."""
    for e in db.q("SELECT * FROM emails WHERE trusted=1 AND (intent IS NULL OR intent='retry') "
                  "ORDER BY received_at"):
        if not handle_trusted(e["id"], e["sender"], e["subject"], e["body"], db.kv_get(f"gmail_id:{e['id']}")):
            break


def handle_trusted(mid, sender, subject, body, gmail_id=None):
    """Returns False when the AI could not read the email yet and it should be tried again later."""
    from .report import status_text
    rules = db.get_rules()
    user = (f"Current rules: {json.dumps(rules)}\nRule meanings: {json.dumps(RULE_DOCS)}\n"
            f"Current status:\n{status_text()}\n\nEMAIL SUBJECT: {subject}\nEMAIL BODY:\n{body}")
    try:
        parsed = llm.ask_json(RULES_SYSTEM, user, purpose="read instruction email", max_tokens=1500)
    except Exception as e:
        tries = db.kv_get(f"email_tries:{mid}", 0) + 1
        db.kv_set(f"email_tries:{mid}", tries)
        busy = isinstance(e, requests.exceptions.RequestException)
        if busy or tries < 3:
            db.ex("UPDATE emails SET intent='retry', action_taken='Received; waiting for the AI, will try again in 5 minutes' WHERE id=?", (mid,))
            db.log("email", f"could not read email {subject} yet, will retry: {e}", "warn")
            return False
        db.ex("UPDATE emails SET intent='error', action_taken=? WHERE id=?", (f"could not interpret: {e}", mid))
        db.log("email", f"could not interpret email {subject}: {e}", "error")
        return True
    db.ex("UPDATE emails SET intent=? WHERE id=?", (parsed.get("intent", "other"), mid))  # from here on, never applied twice
    applied, refused = _apply(parsed, mid)
    when = db.now_utc()
    from .timeutil import fmt_ist, fmt_et
    lines = [f"Received your email \"{subject}\" at {fmt_ist(when)} ({fmt_et(when)})."]
    if applied:
        lines.append("Applied immediately, and in force from now on:\n" + "\n".join(f"  - {a}" for a in applied))
    if refused:
        lines.append("Not applied:\n" + "\n".join(f"  - {r}" for r in refused))
    if parsed.get("answer"):
        lines.append(parsed["answer"])
    if not applied and not refused and not parsed.get("answer"):
        lines.append("I did not find a change to the pilot's conditions in this message, so nothing was changed.")
    lines.append(f"Current status:\n{status_text()}")
    if config.PUBLIC_URL:
        lines.append(f"Dashboard: {config.PUBLIC_URL}/karthik")
    db.ex("UPDATE emails SET intent=?, action_taken=? WHERE id=?",
          (parsed.get("intent", "other"), "; ".join(applied + refused) or "no change", mid))
    try:
        send(sender, "Re: " + subject if not subject.lower().startswith("re:") else subject, "\n\n".join(lines),
             in_reply_to=mid, gmail_id=gmail_id)
        db.ex("UPDATE emails SET replied=1 WHERE id=?", (mid,))
    except Exception as e:
        db.log("email", f"reply failed: {e}", "error")
    return True
