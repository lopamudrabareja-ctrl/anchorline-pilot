# Anchorline Capital: News-Driven Trading Pilot

An autonomous system that reads public company news and filings, trades a $100,000 **Alpaca paper** portfolio
under the committee's rules, explains every trade with the news behind it, emails a report every evening before
the US open, follows rule changes sent by email, and learns which news sources to trust.

Paper trading only (`paper=True` is hard-coded; there is no live-trading switch). Not investment advice.

## How it meets the brief

| Brief requirement | How the system does it |
|---|---|
| Runs on its own, every US trading day | One always-on process: scheduler + dashboard. Jobs run on New York time and check Alpaca's market calendar. |
| Every position opened because of a specific news event | Trades only come from scored news items. Each trade stores the headline, source, URL and the AI's written reason. The Alpaca `client_order_id` links each order to its record. |
| Sold within three trading days | Bracket orders (take-profit + stop-loss) close most trades early. A 3:30 pm ET job force-sells anything on trading day 3 (entry day = day 1). Everything is closed on the pilot's final day so every trade counts as completed. |
| No stock above 10% of the portfolio | New positions are sized at 6%. Every 10 minutes, a check trims any stock that grows past the limit (or past a lower limit set by email). |
| Never run out of cash | Margin is set to 1x and short selling is switched off at the broker on start-up. Sizing uses **cash**, not buying power, and always keeps 15% in cash. |
| At least 20 trades, but no trade without a good reason | Small positions (6%) allow up to 14 at once and 10 new per day. A trade needs score ≥ 0.60 (AI confidence × source trust). Skipped ideas and the reasons are logged and shown. |
| Chooses its sources and how far to trust them | Benzinga (via Alpaca), SEC 8-K filings, and company press releases (PR Newswire, GlobeNewswire). Starting trust: 8-K 1.20, press release 1.10, Benzinga 1.00. |
| Learns from closed trades | When a trade closes, it counts as a win for its source if it beat the S&P 500 (SPY) over the same period, and a loss if not. Trust = 2 × wins / (wins + losses), with the starting values above acting as prior wins/losses. Sources that keep leading to losers count for less. |
| Follows Karthik's emailed change | The inbox is checked every 5 minutes. Only `squad_1@pg27.mesaschool.co` is obeyed, and the email must also pass DKIM/SPF/DMARC checks. The AI turns the email into structured rule changes, which are range-checked, applied immediately, stored, confirmed by reply, and listed in the next report. Other emails are logged but never acted on. |
| Daily evening report, including on quiet days | Sent at 9:00 am ET (7:30 pm IST). Covers what was bought or sold and why, what happened to earlier trades, open positions, today's candidates or why it is quiet, rule changes and emails, and the running cost. |
| Dashboard for three users | `/karthik`: every trade with its reason and news link, source trust, rules, emails, daily cost and activity log. `/family/1`: one family's share (equal 1/14 split assumed; `/family/1`–`/family/14`). `/owner`: summary for Mr Anand. |
| Prompt-injection safety | News text and email bodies are treated as data. Hard limits are enforced in code, not by the AI. |

## Daily timetable (December: IST = ET + 10:30)

| ET | IST | Job |
|---|---|---|
| 08:40 | 19:10 | Pre-market news scan + AI scoring |
| 09:00 | 19:30 | Daily email report to Karthik |
| 09:35 | 20:05 | Place entries (re-checks price jump, cash and limits) |
| 10:05–15:05, every 30 min | 20:35–01:35 | Fresh-news scan + entries |
| every 10 min | | Reconcile fills, 10% check, portfolio snapshot |
| 15:30 | 02:00 | Force-sell positions on trading day 3; on the final pilot day, sell everything |
| 16:10 | 02:40 | Close-out: reconcile, learn, log the day's cost |
| every 5 min, every day | | Read inbox, apply authorised rule changes |

## Deploy (about 20 minutes)

### 1. Gmail relay (lets Railway send and read email)
1. Sign in to the bot's Gmail, open **script.google.com** and create a **New project**.
2. Paste in the contents of `email_relay.gs`. Change `SECRET` to a long random string and save.
3. **Deploy → New deployment → Web app**. Set *Execute as: Me* and *Who has access: Anyone*, then click **Deploy**.
4. Approve the permissions: *Advanced → Go to project (unsafe) → Allow*. This is your own script.
5. Copy the **Web app URL** (it ends in `/exec`).

### 2. GitHub
Create a repo and upload this folder. From a terminal:
```
git init && git add . && git commit -m "Anchorline pilot"
git branch -M main && git remote add origin https://github.com/<you>/anchorline-pilot.git && git push -u origin main
```
(Or use GitHub's web page: *Add file → Upload files*, then drag in everything.)

### 3. Railway
1. **New Project → Deploy from GitHub repo** → choose the repo.
2. Add a **Volume** to the service with mount path `/data`, so the trade journal survives restarts.
3. **Variables → Raw Editor** → paste `.env.example` and fill it in:
   - `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`: the paper keys
   - `LLM_PROVIDER` (`anthropic` / `openai` / `gemini`) and `LLM_API_KEY`
   - `EMAIL_ADDRESS`: the bot Gmail address
   - `EMAIL_RELAY_URL`: the `/exec` URL. `EMAIL_RELAY_SECRET`: the same secret as in the script
   - `DATA_DIR=/data`, `ADMIN_KEY` = any long random string
4. **Settings → Networking → Generate Domain**. Put that URL in `PUBLIC_URL` (this triggers a redeploy).

### 4. Check it works
- `https://<your-app>/admin/run/selftest?key=<ADMIN_KEY>` should show **OK** on every line.
- `https://<your-app>/admin/run/preview_report?key=<ADMIN_KEY>` shows today's report without sending it.
- `https://<your-app>/admin/run/report?key=<ADMIN_KEY>` sends the report now.
- `/admin/run/scan`, `/admin/run/entries`, `/admin/run/inbox` run a job immediately. Watch the Activity log on `/karthik`.
- If the service starts while the market is open, it runs the morning scan and entries straight away.
- Set `DRY_RUN=true` to test the decision-making without placing orders.

## Configuration
All rules have defaults in `app/config.py` (`DEFAULT_RULES`), and an authorised email can change them while the system runs.
The pilot dates come from `PILOT_START_DATE` / `PILOT_END_DATE`. The AI model defaults per provider and can be overridden with `LLM_MODEL`.
For accurate cost figures, set `LLM_PRICE_IN_PER_MTOK` / `LLM_PRICE_OUT_PER_MTOK` (USD per million tokens) to your model's prices.
Family shares can be changed with `FAMILIES_JSON`.

## Code map
`app/news.py` news intake · `app/signals.py` AI scoring · `app/trader.py` entries, exits, 10% check, learning ·
`app/broker.py` Alpaca paper API · `app/mailer.py` email + rule changes · `app/report.py` daily report ·
`app/web.py` + `templates/` dashboard · `app/jobs.py` timetable · `app/selftest.py` connection checks.
