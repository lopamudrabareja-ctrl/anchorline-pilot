"""The daily timetable. Times are New York time (US market hours); IST equivalents in comments (Dec: IST = ET + 10:30)."""
import traceback

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import broker, config, db, mailer, report, trader
from .timeutil import market_day


def _safe(name, fn, *a, trading_day_only=True):
    def run():
        try:
            if trading_day_only and not broker.is_trading_day(market_day()):
                return
            fn(*a)
        except Exception as e:
            db.log(name, f"job failed: {e}\n{traceback.format_exc()[-1500:]}", "error")
    run.__name__ = name
    return run


def premarket():
    trader.reconcile()
    trader.scan("premarket")


def intraday():
    trader.scan("intraday")
    trader.run_entries("intraday")
    trader.reconcile()


def frequent():
    trader.reconcile()
    trader.enforce_concentration()
    trader.snapshot()


JOBS = {
    # name: (function, cron kwargs, trading-days-only)
    "premarket_scan": (premarket, dict(hour=8, minute=40), True),                    # 19:10 IST
    "daily_report": (report.send_daily, dict(hour=9, minute=0), True),               # 19:30 IST
    "open_entries": (lambda: trader.run_entries("open"), dict(hour=9, minute=35), True),  # 20:05 IST
    "intraday": (intraday, dict(hour="10-14", minute="5,35"), True),                 # every 30 min, 20:35-01:05 IST
    "late_intraday": (intraday, dict(hour=15, minute=5), True),                       # 01:35 IST
    "frequent": (frequent, dict(hour="9-15", minute="*/10"), True),                  # reconcile + 10% check
    "forced_exits": (trader.run_forced_exits, dict(hour=15, minute=30), True),       # 02:00 IST
    "end_of_day": (trader.end_of_day, dict(hour=16, minute=10), True),               # 02:40 IST
    "inbox": (mailer.process_inbox, dict(minute="*/5"), False),                      # every 5 min, every day
}


def start():
    sched = BackgroundScheduler(timezone=config.MARKET_TZ,
                                job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 900})
    for name, (fn, cron, tdo) in JOBS.items():
        dow = None if name == "inbox" else "mon-fri"
        sched.add_job(_safe(name, fn, trading_day_only=tdo),
                      CronTrigger(day_of_week=dow, timezone=config.MARKET_TZ, **cron), id=name)
    sched.start()
    db.log("scheduler", "started: " + ", ".join(f"{j.id} next {j.next_run_time:%a %H:%M %Z}" for j in sched.get_jobs()))
    return sched


def catch_up():
    """On start-up during market hours, do the morning work now so the day is not lost."""
    try:
        trader.reconcile()
        trader.snapshot()
        if broker.clock()["is_open"]:
            db.log("startup", "market is open: running the morning scan and entries now")
            trader.scan("catchup")
            trader.run_entries("catchup")
    except Exception as e:
        db.log("startup", f"catch-up failed: {e}", "error")


RUNNABLE = {
    "scan": lambda: trader.scan("catchup"), "entries": lambda: trader.run_entries("manual"),
    "reconcile": trader.reconcile, "exits": trader.run_forced_exits, "concentration": trader.enforce_concentration,
    "snapshot": trader.snapshot, "inbox": mailer.process_inbox, "report": report.send_daily,
    "eod": trader.end_of_day,
}
