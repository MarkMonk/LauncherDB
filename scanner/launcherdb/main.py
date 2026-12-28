"""Entry point: `python -m launcherdb.main COMMAND`.

    serve                          scheduler (default)
    full | light                   run a full scan / light check now
    analyse                        recompute duplicates and trust scores now
    imports                        run the history imports now (Workshop change notes, BattleMetrics)
    override IP:PORT genuine|fake|clear   mark a server by hand
    status | init-db
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sys
import threading
import time

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import analysis, config, db, quick, redact, scan, status

log = logging.getLogger("launcherdb")
_lock = threading.Lock()  # never run two scans at once
_imports_lock = threading.Lock()  # history imports run beside scans, never twice at once


def _run(kind: str) -> None:
    if not _lock.acquire(blocking=False):
        log.info("Skipping %s: another scan is still running", kind)
        return
    try:
        asyncio.run(scan.full_scan() if kind == "full" else scan.light_check())
    finally:
        _lock.release()
    status.log_status(full=kind == "full")


def _imports() -> None:
    """Change-note dates for the top mods, then BattleMetrics history for trusted servers."""
    if not _imports_lock.acquire(blocking=False):
        log.info("Skipping history imports: already running")
        return
    import httpx

    from . import battlemetrics, discord_invites, workshop_history

    async def go(conn):
        # The two sites are independent and both slow (Steam's back-off waits minutes), so they
        # run side by side, each with its own database connection.
        async def one(name, fn):
            c = db.connect()
            try:
                async with httpx.AsyncClient(headers={"User-Agent": "LauncherDB scanner"}) as client:
                    r = await fn(c, client)
                log.info("%s: %s", name, r)
                return r
            except Exception:  # noqa: BLE001
                c.rollback()
                log.exception("%s import failed", name)
                return None
            finally:
                c.close()

        names = ["BattleMetrics history", "Discord communities"]
        jobs = [one(names[0], battlemetrics.backfill), one(names[1], discord_invites.backfill)]
        if config.IS_DAYZ and config.CHANGELOG_ENABLED:   # Workshop mods are DayZ's
            names.append("Workshop change notes")
            jobs.append(one(names[2], workshop_history.backfill))
        results = dict(zip(names, await asyncio.gather(*jobs)))
        return results.get("Workshop change notes", {}), results["BattleMetrics history"]

    try:
        conn = db.connect()
        run_id = db.start_run(conn, "imports")
        w, b = asyncio.run(go(conn))
        db.finish_run(conn, run_id, mods_fetched=(w or {}).get("mods"),
                      servers_queried=(b or {}).get("matched"), servers_answered=(b or {}).get("imported"),
                      error=None if w is not None and b is not None else "see log")
        conn.close()
    finally:
        _imports_lock.release()
    status.log_status()


def _imports_pending() -> bool:
    from . import battlemetrics, discord_invites, workshop_history
    conn = db.connect()
    try:
        return (config.IS_DAYZ and config.CHANGELOG_ENABLED
                and bool(workshop_history.top_mods(conn, config.CHANGELOG_TOP_MODS))) or \
            (config.BM_ENABLED and bool(battlemetrics.candidates(conn))) or discord_invites.pending(conn)
    finally:
        conn.close()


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
            "SELECT 1 FROM scan_runs WHERE kind = 'full' AND error IS NULL AND servers_listed > 0 "
            "AND finished_at > now() - interval '20 hours' LIMIT 1"
        )
        done = cur.fetchone() is not None
    conn.close()
    return done


def _history_catch_up(conn) -> None:
    """Fill history tables from data already stored (idempotent, safe to run every start)."""
    from . import moves, names, restarts, totals, uptime
    now = dt.datetime.now(dt.timezone.utc)
    try:
        daily, updates = db.seed_mod_history(conn)
        n = db.refresh_names(conn, now.date()) if db.meta_get(conn, "names_version") != names.PARSER_VERSION else 0
        db.meta_set(conn, "names_version", names.PARSER_VERSION)
        if db.meta_get(conn, "last_populated_backfill") is None:
            log.info("Last-populated times filled for %d servers", db.backfill_last_populated(conn))
            db.meta_set(conn, "last_populated_backfill", "1")
        if config.IS_SDTD:   # servers stored before 7DTD got its community label
            fixed = db.label_unknown_community(conn)
            if fixed:
                log.info("Labelled %d 7 Days to Die servers community (no kind before)", fixed)
        filled = totals.backfill(conn)
        from . import current
        current.refresh(conn)
        scan.log_left_out(conn)
        moves.run(conn, now)
        uptime.backfill(conn)
        restarts.run(conn, now, lookback_hours=24 * restarts.WINDOW_DAYS)
        log.info("History catch-up: %d mod-day rows, %d mod updates, %d names parsed, "
                 "totals for %d earlier checks", daily, updates, n, filled)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("History catch-up failed")


def triggers(crons: str) -> list[CronTrigger]:
    return [CronTrigger.from_crontab(c.strip(), timezone="UTC") for c in crons.split(";") if c.strip()]


def extra_checks() -> list[CronTrigger]:
    return triggers(config.EXTRA_CHECKS_CRON)


def _run_quick(busy: bool = False) -> None:
    """A quick or busy check (quick.py), unless a regular one is running."""
    if not _lock.acquire(blocking=False):
        log.info("Skipping quick check: another scan is still running")
        return
    try:
        asyncio.run(quick.run(busy))
    finally:
        _lock.release()


def serve() -> None:
    if not config.STEAM_API_KEY:
        raise SystemExit("STEAM_API_KEY is not set")
    _wait_for_db()
    # Only the scheduler process may close runs: nothing else is scanning when it starts.
    conn = db.connect()
    n = db.close_interrupted_runs(conn)
    if n:
        log.info("Marked %d unfinished scan run(s) as interrupted", n)
    from . import hosting, playerlist, rdap
    rdap.clean_holders(conn)  # apply parser fixes to stored blocks
    hosting.remap(conn)  # apply provider-table changes to stored lookups
    n = playerlist.rejudge(conn)  # apply player-list rule changes to recent checks
    if n:
        log.info("Re-judged %d stored player-list checks", n)
    try:
        db.migrate_mod_lists(conn)   # before anything reads mod lists
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Copying the old mod lists failed; the old table is untouched")
    if config.IS_SCUM:   # before anything compares or shows the lock
        from . import scum_cleanup
        scum_cleanup.fix_passwords_once(conn)
    scan.analyse(conn)   # apply exclusion and threshold changes now, not at the next check
    _history_catch_up(conn)
    conn.close()
    sched = BlockingScheduler(timezone="UTC")
    sched.add_job(_run, CronTrigger.from_crontab(config.FULL_SCAN_CRON, timezone="UTC"),
                  args=["full"], id="full", max_instances=1, coalesce=True)
    sched.add_job(_run, CronTrigger.from_crontab(config.LIGHT_CHECK_CRON, timezone="UTC"),
                  args=["light"], id="light", max_instances=1, coalesce=True)
    extra = extra_checks()
    for i, trigger in enumerate(extra):
        sched.add_job(_run, trigger, args=["light"], id=f"light-extra-{i}", max_instances=1, coalesce=True)
    if extra:
        log.info("Extra light checks: '%s' (UTC)", config.EXTRA_CHECKS_CRON)
    for i, trigger in enumerate(triggers(config.QUICK_CHECK_CRON)):
        sched.add_job(_run_quick, trigger, id=f"quick-{i}", max_instances=1, coalesce=True)
    if config.QUICK_CHECK_CRON:
        log.info("Quick checks: '%s' (UTC)", config.QUICK_CHECK_CRON)
    for i, trigger in enumerate(triggers(config.BUSY_CHECK_CRON)):
        sched.add_job(_run_quick, trigger, args=[True], id=f"busy-{i}", max_instances=1, coalesce=True)
    if config.BUSY_CHECK_CRON:
        log.info("Busy checks: '%s' (UTC)", config.BUSY_CHECK_CRON)
    if config.STATUS_EVERY_MIN > 0:
        sched.add_job(status.log_status, "interval", minutes=config.STATUS_EVERY_MIN, id="status",
                      max_instances=1, coalesce=True, next_run_time=dt.datetime.now(dt.timezone.utc))
    else:
        status.log_status()   # summary at start-up and after every check and import; full after full scans
    sched.add_job(_imports, CronTrigger.from_crontab(config.IMPORTS_CRON, timezone="UTC"),
                  id="imports", max_instances=1, coalesce=True)
    if _imports_pending():
        delay = dt.timedelta(minutes=config.STARTUP_IMPORTS_DELAY_MIN)   # spaced per game (config)
        sched.add_job(_imports, "date", run_date=dt.datetime.now(dt.timezone.utc) + delay,
                      id="startup-imports")
    if config.IS_SCUM:   # one-off: remove the checks that repeated SCUM's frozen list on 20 Dec (scum_cleanup.py)
        from . import scum_cleanup
        at = max(dt.datetime(2026, 12, 20, 17, 30, tzinfo=dt.timezone.utc),
                 dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=3))
        sched.add_job(scum_cleanup.run_once, "date", id="scum-cleanup", run_date=at)
    if config.IS_RUST:   # one-off look at suspect player lists (probe_lists.py); does nothing once done
        from . import probe_lists
        sched.add_job(probe_lists.run_once, "date", id="probe-playerlists",
                      run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=3))
        from . import probe_rust_rules   # one-off: what Rust servers publish in their rules
        sched.add_job(probe_rust_rules.run_once, "date", id="probe-rust-rules",
                      run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2, seconds=30))
    if config.IS_DAYZ:   # one-off: how Steam lists Conan Exiles (probe_conan.py); does nothing once done
        from . import probe_conan
        sched.add_job(probe_conan.run_once, "date", id="probe-conan",
                      run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=3))
    if config.RUN_FULL_SCAN_ON_START and not _full_scan_done_today():
        sched.add_job(_run, "date", run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5),
                      args=["full"], id="startup-full")
    log.info("Scheduler started for %s: full scan '%s', light check '%s' (UTC)", config.GAMES[config.GAME]["name"],
             config.FULL_SCAN_CRON, config.LIGHT_CHECK_CRON)
    sched.start()


def main() -> None:
    redact.setup_logging(config.LOG_LEVEL)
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
    elif cmd == "analyse":
        _wait_for_db()
        conn = db.connect()
        print(analysis.run(conn))
        conn.close()
    elif cmd == "override":
        if len(sys.argv) != 4 or sys.argv[3] not in ("genuine", "fake", "clear"):
            raise SystemExit("Usage: override IP:PORT genuine|fake|clear")
        _wait_for_db()
        conn = db.connect()
        n = analysis.set_override(conn, sys.argv[2], None if sys.argv[3] == "clear" else sys.argv[3])
        print(f"{n} server(s) updated")
        if n:
            print(analysis.run(conn))
        conn.close()
    elif cmd == "imports":
        _wait_for_db()
        _imports()
    elif cmd in ("full", "light"):
        _wait_for_db()
        _run(cmd)
    else:
        raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
