"""All settings. Secrets come from environment variables (set them in Railway), never from code."""
import json
import os
from datetime import date


def _env(name, default=""):
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _bool(name, default=False):
    return _env(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# --- Alpaca (PAPER ONLY: hard-coded, there is no switch to live trading) ---
ALPACA_API_KEY = _env("ALPACA_API_KEY")
ALPACA_SECRET_KEY = _env("ALPACA_SECRET_KEY")
ALPACA_PAPER = True
ALPACA_DATA_URL = "https://data.alpaca.markets"
ALPACA_TRADING_URL = "https://paper-api.alpaca.markets"

# --- AI model (any one provider) ---
LLM_PROVIDER = _env("LLM_PROVIDER", "anthropic").lower()  # anthropic | openai | gemini
LLM_API_KEY = _env("LLM_API_KEY")
_DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-5-mini", "gemini": "gemini-2.5-flash"}
_DEFAULT_PRICES = {"anthropic": (3.0, 15.0), "openai": (0.25, 2.0), "gemini": (0.30, 2.50)}  # USD per 1M tokens in/out
LLM_MODEL = _env("LLM_MODEL", _DEFAULT_MODELS.get(LLM_PROVIDER, ""))
LLM_FALLBACK_MODELS = [m.strip() for m in _env("LLM_FALLBACK_MODELS").split(",") if m.strip()]  # tried if LLM_MODEL is overloaded
LLM_PRICE_IN = float(_env("LLM_PRICE_IN_PER_MTOK", _DEFAULT_PRICES.get(LLM_PROVIDER, (1, 5))[0]))
LLM_PRICE_OUT = float(_env("LLM_PRICE_OUT_PER_MTOK", _DEFAULT_PRICES.get(LLM_PROVIDER, (1, 5))[1]))

# --- Email (the bot's own mailbox) ---
EMAIL_ADDRESS = _env("EMAIL_ADDRESS")
EMAIL_PASSWORD = _env("EMAIL_PASSWORD")  # Gmail: an App Password, not the normal password
SMTP_HOST = _env("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_env("SMTP_PORT", "587"))
IMAP_HOST = _env("IMAP_HOST", "imap.gmail.com")
# Railway's Hobby plan blocks SMTP. If EMAIL_RELAY_URL is set, mail is sent and read through a small Google
# Apps Script in the bot's Gmail (see email_relay.gs) over HTTPS instead of SMTP/IMAP.
EMAIL_RELAY_URL = _env("EMAIL_RELAY_URL")
EMAIL_RELAY_SECRET = _env("EMAIL_RELAY_SECRET")
REPORT_TO = _env("REPORT_TO", "squad_1@pg27.mesaschool.co")
# Only these senders may change the pilot's conditions.
AUTHORISED_SENDERS = [s.strip().lower() for s in _env("AUTHORISED_SENDERS", REPORT_TO).split(",") if s.strip()]

# --- Pilot ---
PILOT_START = date.fromisoformat(_env("PILOT_START_DATE", "2026-12-14"))
PILOT_END = date.fromisoformat(_env("PILOT_END_DATE", "2026-12-18"))
STARTING_CAPITAL = float(_env("STARTING_CAPITAL", "100000"))
MARKET_TZ = "America/New_York"
DISPLAY_TZ = "Asia/Kolkata"

# --- Running ---
DATA_DIR = _env("DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data"))
PORT = int(_env("PORT", "8080"))
PUBLIC_URL = _env("PUBLIC_URL", "").rstrip("/")
ADMIN_KEY = _env("ADMIN_KEY")
DRY_RUN = _bool("DRY_RUN", False)
HOSTING_COST_PER_DAY = float(_env("HOSTING_COST_PER_DAY", "0.17"))  # ~ $5/month
SEC_USER_AGENT = _env("SEC_USER_AGENT", f"AnchorlinePilot research {EMAIL_ADDRESS or 'contact@example.com'}")
PRESS_FEEDS = [u.strip() for u in _env(
    "PRESS_FEEDS",
    "https://www.prnewswire.com/rss/news-releases-list.rss,"
    "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
).split(",") if u.strip()]

# --- Committee rules (defaults). Karthik's emails can change these at runtime (stored in the DB). ---
DEFAULT_RULES = {
    "max_position_pct": 0.10,        # committee rule: no stock above 10% of the portfolio
    "target_position_pct": 0.06,     # normal size of a new position
    "min_cash_buffer_pct": 0.15,     # always keep this much cash (never run out of cash)
    "max_hold_days": 3,              # sell by the close of the 3rd trading day (entry day = day 1)
    "max_new_trades_per_day": 10,
    "max_open_positions": 14,
    "min_score": 0.60,               # AI confidence x source trust needed to trade
    "stop_loss_pct": 0.04,
    "take_profit_pct": 0.06,
    "max_gap_pct": 0.08,             # skip if the stock already jumped this much (news priced in)
    "min_price": 5.0,
    "news_max_age_hours": 18,
    "trading_paused": False,
    "excluded_tickers": [],
    "blocked_sources": [],
    "policy_notes": [],              # free-text instructions from Karthik, given to the AI on every decision
    "extra_report_recipients": [],
}

# Allowed ranges for changes that arrive by email. Outside these the change is refused and explained.
RULE_LIMITS = {
    "max_position_pct": (0.01, 0.50),     # never "everything in one stock"
    "target_position_pct": (0.005, 0.50),
    "min_cash_buffer_pct": (0.02, 1.0),   # can never go below 2%: the account must never run out of cash
    "max_hold_days": (1, 10),
    "max_new_trades_per_day": (0, 50),
    "max_open_positions": (0, 50),
    "min_score": (0.0, 2.0),
    "stop_loss_pct": (0.005, 0.5),
    "take_profit_pct": (0.005, 1.0),
    "max_gap_pct": (0.0, 1.0),
    "min_price": (0.0, 1000.0),
    "news_max_age_hours": (1, 96),
}

# Starting trust per news source, as pseudo wins/losses. Trust multiplier = 2 * wins / (wins + losses),
# so 1.0 is neutral. Official filings start a little higher than news-site coverage.
SOURCE_PRIORS = {
    "sec_8k": (2.4, 1.6),          # company's own legal filing: facts are reliable
    "press_release": (2.2, 1.8),   # company's own announcement via a wire
    "benzinga": (2.0, 2.0),        # news site: mixes facts with commentary and analyst notes
}
DEFAULT_PRIOR = (2.0, 2.0)

# 14 client families. Shares are not given in the brief, so we assume an equal split (edit FAMILIES_JSON to change).
_fam = _env("FAMILIES_JSON", "")
if _fam:
    FAMILIES = json.loads(_fam)
else:
    FAMILIES = [{"id": i, "name": f"Family {i:02d}", "share": 1 / 14} for i in range(1, 15)]
