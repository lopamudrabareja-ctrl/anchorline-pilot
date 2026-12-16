"""Dashboard: Karthik (full picture), a client family (their share), Mr Anand (summary)."""
import json
import threading

from flask import Flask, abort, jsonify, render_template, request

from . import config, db, state
from .timeutil import fmt_et, fmt_ist

app = Flask(__name__)


@app.template_filter("money")
def _money(x):
    return "-" if x is None else (f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}")


@app.template_filter("pct")
def _pct(x, signed=True):
    if x is None:
        return "-"
    x = 0.0 if abs(x) < 0.00005 else x  # never show "-0.00%"
    return f"{x:+.2%}" if signed and x else f"{x:.2%}" if signed else f"{x:.1%}"


@app.template_filter("ist")
def _ist(x):
    return fmt_ist(x)


@app.template_filter("et")
def _et(x):
    return fmt_et(x)


@app.template_filter("cls")
def _cls(x):
    return "" if x is None else ("pos" if x > 0 else "neg" if x < 0 else "")


def _chart(s, scale=1.0):
    labels = [fmt_ist(p["at"]) for p in s["snaps"]]
    port = [round((p["equity"] / config.STARTING_CAPITAL - 1) * 100, 3) for p in s["snaps"]]
    spy0 = db.kv_get("spy_start")
    spy = [round((p["spy"] / spy0 - 1) * 100, 3) if p["spy"] and spy0 else None for p in s["snaps"]]
    value = [round(p["equity"] * scale, 2) for p in s["snaps"]]
    return json.dumps({"labels": labels, "port": port, "spy": spy, "value": value})


@app.template_filter("ist_time")
def _ist_time(x):
    return fmt_ist(x, with_date=False)


@app.template_filter("pc")
def _pc(x):
    """0.15 -> 15%, 0.075 -> 7.5%: for rules and limits."""
    return "-" if x is None else f"{round(x * 100, 2):g}%"


@app.template_filter("label")
def _label(x):
    """clinical_guideline -> Clinical guideline"""
    x = (x or "news event").replace("_", " ").replace("/", " / ").strip()
    return x[:1].upper() + x[1:]


SOURCE_NAMES = {"benzinga": "Benzinga", "sec_8k": "SEC filing", "press_release": "Press release"}


@app.template_filter("source")
def _source(x):
    return SOURCE_NAMES.get(x, _label(x))


@app.template_filter("why")
def _why(t):
    """The plain reason for a trade, without the event label in front or the scoring details behind."""
    text, event = (t["reason"] or "").split(" | ")[0], f"{t['event_type']}: "
    return text[len(event):] if text.startswith(event) else text


def _today(s, name, scale=1.0):
    """One plain-English sentence about today."""
    if not s["live"]:
        return "Today's change is not available right now because the broker cannot be reached."
    change, before = s["day_change"], s["equity"] - s["day_change"]
    n = len(s["open"])
    held = f"{s['invested'] / s['equity']:.0%} of it is in {n} stock{'' if n == 1 else 's'} and the rest is in cash" if n else "all of it is in cash"
    if abs(change * scale) < 0.005:
        return f"Today {name} has not changed, and {held}."
    return (f"Today {name} is {'up' if change > 0 else 'down'} {_money(abs(change * scale))} "
            f"({abs(change / before):.2%}), and {held}.")


def _common(s):
    return {"cfg": config, "families": config.FAMILIES, "x": state.extras(s)}


@app.route("/")
def index():
    s = state.get()
    return render_template("index.html", s=s, chart=_chart(s), today=_today(s, "the portfolio"), **_common(s))


@app.route("/karthik")
def karthik():
    s = state.get()
    return render_template("karthik.html", s=s, chart=_chart(s), **_common(s))


@app.route("/family/<int:fid>")
def family(fid):
    fam = next((f for f in config.FAMILIES if f["id"] == fid), None)
    if not fam:
        abort(404)
    s = state.get()
    share = fam["share"]
    return render_template("family.html", s=s, fam=fam, share=share, start=config.STARTING_CAPITAL * share,
                           chart=_chart(s, share), today=_today(s, "your share", share), **_common(s))


@app.route("/owner")
def owner():
    s = state.get()
    return render_template("owner.html", s=s, today=_today(s, "the portfolio"), chart=_chart(s), **_common(s))


@app.route("/healthz")
def healthz():
    return {"ok": True, "time": db.iso()}


@app.route("/api/state")
def api_state():
    s = state.get()
    keep = {k: s[k] for k in ("equity", "cash", "total_return", "spy_return", "completed", "win_rate", "total_cost")}
    keep["open"] = [{k: t.get(k) for k in ("ticker", "qty", "entry_price", "reason", "news_url")} for t in s["open"]]
    return jsonify(keep)


@app.route("/admin/run/<job>")
def admin_run(job):
    """Manually trigger a job, e.g. /admin/run/scan?key=YOUR_ADMIN_KEY (for testing)."""
    from .jobs import RUNNABLE
    if not config.ADMIN_KEY or request.args.get("key") != config.ADMIN_KEY:
        abort(403)
    if job == "selftest":
        from .selftest import run
        return "<pre>" + run() + "</pre>"
    if job == "preview_report":
        from .report import build
        subject, text, _ = build()
        return "<pre>" + subject + "\n\n" + text + "</pre>"
    if job not in RUNNABLE:
        abort(404)
    threading.Thread(target=RUNNABLE[job], daemon=True).start()
    return f"started {job}. Check /karthik in a minute (Activity log at the bottom)."
