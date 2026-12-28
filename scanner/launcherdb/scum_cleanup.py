"""One-off: remove the SCUM checks of 20 Dec 2026 that repeated a frozen master list.

SCUM's master list stopped updating at about 01:22 UTC on 20 Dec 2026: every proxy kept
serving the same snapshot (4,903 records, 3,203 players), and checks from 03:22 on stored
copies of it. scum_master.py now refuses such lists; this removes the copies already stored,
so player history and typical-player curves aren't flattened by them.

A check counts as a copy when every server's player counts are exactly those of the 01:22
check (a live list never repeats like that two hours apart). Its player_checks and
check_totals rows are deleted, and its scan_runs row is kept but marked as stale, so the
run history stays truthful. Runs once (meta 'cleanup_scum_frozen_20dec'), scheduled by
main.serve for the SCUM scanner after the 17:22 check.
"""
from __future__ import annotations

import datetime as dt
import logging

from . import db, scum_master

log = logging.getLogger(__name__)

META_KEY = "cleanup_scum_frozen_20dec"
REFERENCE = dt.datetime(2026, 12, 20, 1, 22, tzinfo=dt.timezone.utc)   # first check with the snapshot
WINDOW_END = dt.datetime(2026, 12, 21, 0, 0, tzinfo=dt.timezone.utc)
NOTE = "list stale: SCUM master list frozen since 01:22 UTC; check removed afterwards"

_SIG = """SELECT md5(string_agg(server_id || ':' || coalesce(steam_players, -1) || ':' ||
                               coalesce(a2s_players, -1), ',' ORDER BY server_id))
          FROM player_checks WHERE checked_at = %s"""


def frozen_checks(cur) -> list[dt.datetime]:
    cur.execute(_SIG, (REFERENCE,))
    ref = cur.fetchone()[0]
    if ref is None:
        return []
    cur.execute("SELECT DISTINCT checked_at FROM player_checks WHERE checked_at > %s AND checked_at < %s "
                "ORDER BY 1", (REFERENCE, WINDOW_END))
    out = []
    for (at,) in cur.fetchall():
        cur.execute(_SIG, (at,))
        if cur.fetchone()[0] == ref:
            out.append(at)
    return out


def run(conn) -> dict:
    with conn.cursor() as cur:
        times = frozen_checks(cur)
        rows = totals = runs = 0
        if times:
            cur.execute("DELETE FROM player_checks WHERE checked_at = ANY(%s)", (times,))
            rows = cur.rowcount
            cur.execute("DELETE FROM check_totals WHERE checked_at = ANY(%s)", (times,))
            totals = cur.rowcount
            cur.execute("""UPDATE scan_runs SET error = %s
                           WHERE kind IN ('light', 'full') AND error IS NULL
                             AND date_trunc('minute', started_at) = ANY(%s)""", (NOTE, times))
            runs = cur.rowcount
    db.meta_set(conn, META_KEY, dt.datetime.now(dt.timezone.utc).isoformat())
    conn.commit()
    rep = {"checks": [t.strftime("%H:%M") for t in times], "player_rows": rows, "total_rows": totals,
           "runs_marked": runs}
    log.info("SCUM frozen-list cleanup: %s", rep)
    return rep


def run_once() -> None:
    """Scheduler job. Never raises."""
    conn = db.connect()
    try:
        if db.meta_get(conn, META_KEY):
            return
        run(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("SCUM frozen-list cleanup failed")
    finally:
        conn.close()


PASSWORD_KEY = "scum_password_from_flags"


def fix_passwords_once(conn) -> None:
    """One-off: until 28 Dec 2026 every SCUM server was stored as having no password, because the
    lock (flags 0x02, scum_master.py) wasn't read. Forget that value, so the correction isn't
    recorded as ~1,900 servers adding a password, and fill in the newest day from the stored
    flags. Never raises."""
    try:
        if db.meta_get(conn, PASSWORD_KEY):
            return
        with conn.cursor() as cur:
            cur.execute("UPDATE server_state SET state = state - 'password' WHERE state ? 'password'")
            states = cur.rowcount
            cur.execute("UPDATE server_snapshots SET password = NULL WHERE password IS NOT NULL")
            days = cur.rowcount
            cur.execute("""UPDATE server_snapshots n SET password = ((s.settings->>'flags')::int & %s) <> 0
                           FROM servers s
                           WHERE s.id = n.server_id AND n.date = (SELECT max(date) FROM server_snapshots)
                             AND s.settings->>'flags' ~ '^[0-9]+$'""", (scum_master.FLAG_PASSWORD,))
            filled = cur.rowcount
        db.meta_set(conn, PASSWORD_KEY, dt.datetime.now(dt.timezone.utc).isoformat())   # commits it all
        log.info("SCUM passwords: forgot %d wrong states and %d wrong days, filled %d from the flags",
                 states, days, filled)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Correcting the stored SCUM passwords failed")
