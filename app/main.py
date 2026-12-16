"""Start everything: database, broker safety settings, the scheduler, and the dashboard (one process)."""
import threading

from waitress import serve

from . import broker, config, db, jobs
from .web import app


def main():
    db.init()
    db.log("startup", f"Anchorline pilot starting (paper trading, dry_run={config.DRY_RUN})")
    if config.ALPACA_API_KEY:
        broker.ensure_safe_account()
        jobs.start()
        threading.Thread(target=jobs.catch_up, daemon=True).start()
    else:
        db.log("startup", "ALPACA_API_KEY not set: dashboard only, no trading", "warn")
    serve(app, host="0.0.0.0", port=config.PORT, threads=8)


if __name__ == "__main__":
    main()
