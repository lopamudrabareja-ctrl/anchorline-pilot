"""Checks every connection once and reports what works. Run: python -m app.selftest  (or /admin/run/selftest?key=...)"""
import imaplib
import smtplib
from datetime import timedelta


def run():
    from . import broker, config, db, llm
    out = []

    def check(name, fn):
        try:
            out.append(f"OK    {name}: {fn()}")
        except Exception as e:
            out.append(f"FAIL  {name}: {e}")

    db.init()
    check("settings", lambda: f"AI={config.LLM_PROVIDER}/{config.LLM_MODEL}, email={config.EMAIL_ADDRESS or 'NOT SET'} via {'Gmail relay' if config.EMAIL_RELAY_URL else 'SMTP/IMAP'}, "
                              f"reports to={config.REPORT_TO}, dry_run={config.DRY_RUN}, pilot={config.PILOT_START}..{config.PILOT_END}")
    check("alpaca account (paper)", lambda: broker.account())
    check("alpaca safety settings", lambda: broker.trading().get_account_configurations())
    check("market clock", lambda: broker.clock())
    def spy_price():
        px = broker.price("SPY")
        if not px:
            raise RuntimeError("no price returned (see the Activity log for the reason)")
        return px

    check("price data (SPY)", spy_price)
    check("benzinga news (last 6h)", lambda: __import__("app.news", fromlist=["x"]).fetch_benzinga(db.now_utc() - timedelta(hours=6)))
    check("SEC 8-K feed", lambda: __import__("app.news", fromlist=["x"]).fetch_sec_8k(db.now_utc() - timedelta(hours=6), max_exhibits=2))
    check("press wires", lambda: __import__("app.news", fromlist=["x"]).fetch_press(db.now_utc() - timedelta(hours=6)))
    check("AI model", lambda: llm.ask_json("Reply with JSON only.", 'Return {"ok": true}', purpose="selftest", max_tokens=50))

    def smtp():
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(config.EMAIL_ADDRESS, config.EMAIL_PASSWORD)
        return "login ok"

    def imap():
        m = imaplib.IMAP4_SSL(config.IMAP_HOST)
        m.login(config.EMAIL_ADDRESS, config.EMAIL_PASSWORD)
        m.select("INBOX")
        m.logout()
        return "login ok"

    if config.EMAIL_RELAY_URL:
        from .mailer import relay
        check("email relay (Gmail Apps Script)", lambda: relay("ping"))
    else:
        check("email sending (SMTP)", smtp)
        check("email reading (IMAP)", imap)
    return "\n".join(out)


if __name__ == "__main__":
    print(run())
