from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import config

ET = ZoneInfo(config.MARKET_TZ)
IST = ZoneInfo(config.DISPLAY_TZ)


def now_et():
    return datetime.now(timezone.utc).astimezone(ET)


def market_day():
    """Today's date in New York (the trading day)."""
    return now_et().date()


def parse(ts):
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    s = str(ts).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_ist(ts, with_date=True):
    dt = parse(ts)
    if not dt:
        return ""
    return dt.astimezone(IST).strftime("%d %b %H:%M IST" if with_date else "%H:%M IST")


def fmt_et(ts):
    dt = parse(ts)
    return dt.astimezone(ET).strftime("%d %b %H:%M ET") if dt else ""
