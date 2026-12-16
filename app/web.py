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
    return "-" if x is None else (f"{x:+.2%}" if signed else f"{x:.1%}")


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


def _common():
    return {"cfg": config, "families": config.FAMILIES}


@app.route("/")
def index():
    return render_template("index.html", s=state.get(), **_common())


@app.route("/karthik")
def karthik():
    s = state.get()
    return render_template("karthik.html", s=s, chart=_chart(s), **_common())


@app.route("/family/<int:fid>")
def family(fid):
    fam = next((f for f in config.FAMILIES if f["id"] == fid), None)
    if not fam:
        abort(404)
    s = state.get()
    share = fam["share"]
    return render_template("family.html", s=s, fam=fam, share=share, start=config.STARTING_CAPITAL * share,
                           chart=_chart(s, share), **_common())


@app.route("/owner")
def owner():
    s = state.get()
    return render_template("owner.html", s=s, chart=_chart(s), **_common())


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
