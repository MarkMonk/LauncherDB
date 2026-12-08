"""Entry point: `python -m launcherdb.main [serve|full|light|init-db]`."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sys
import threading
import time

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import config, db, scan, status

log = logging.getLogger("launcherdb")
_lock = threading.Lock()  # never run two scans at once


def _run(kind: str) -> None:
    if not _lock.acquire(blocking=False):
        log.info("Skipping %s: another scan is still running", kind)
        return
    try:
        asyncio.run(scan.full_scan() if kind == "full" else scan.light_check())
    finally:
        _lock.release()
    status.log_status()


def _wait_for_db(tries: int = 30) -> None:
    for i in range(tries):
        try:
            conn = db.connect()
            db.init_schema(conn)
            conn.close()
            return
        except Exception as e:  # noqa: BLE001
            log.info("Waiting for database (%s)", e)
            time.sleep(2)
    raise SystemExit("Database not reachable")


def _full_scan_done_today() -> bool:
    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM scan_runs WHERE kind = 'full' AND error IS NULL "
            "AND finished_at >= date_trunc('day', now()) LIMIT 1"
        )
        done = cur.fetchone() is not None
    conn.close()
    return done


def serve() -> None:
    if not config.STEAM_API_KEY:
        raise SystemExit("STEAM_API_KEY is not set")
    _wait_for_db()
    sched = BlockingScheduler(timezone="UTC")
    sched.add_job(_run, CronTrigger.from_crontab(config.FULL_SCAN_CRON, timezone="UTC"),
                  args=["full"], id="full", max_instances=1, coalesce=True)
    sched.add_job(_run, CronTrigger.from_crontab(config.LIGHT_CHECK_CRON, timezone="UTC"),
                  args=["light"], id="light", max_instances=1, coalesce=True)
    sched.add_job(status.log_status, "interval", minutes=15, id="status", max_instances=1,
                  coalesce=True, next_run_time=dt.datetime.now(dt.timezone.utc))
    if config.RUN_FULL_SCAN_ON_START and not _full_scan_done_today():
        sched.add_job(_run, "date", run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5),
                      args=["full"], id="startup-full")
    log.info("Scheduler started: full scan '%s', light check '%s' (UTC)",
             config.FULL_SCAN_CRON, config.LIGHT_CHECK_CRON)
    sched.start()


def main() -> None:
    logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "status":
        _wait_for_db()
        print(status.MARKER + __import__("json").dumps(status.collect(), indent=2))
    elif cmd == "init-db":
        _wait_for_db()
    elif cmd in ("full", "light"):
        _wait_for_db()
        _run(cmd)
    else:
        raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
