"""Does the hash a DayZ server reports for a mod change when the mod updates on the Workshop?

Every mod in a server's A2S_RULES mod list carries a 32-bit hash. If it is derived from the
mod's files, a new Workshop version gives a new hash once servers restart with it, and the
hash tells which version a server runs: "this server runs an older version than the Workshop"
(players would get a version mismatch). If it is derived from something fixed (the name, the
key), it never changes and only identifies the mod.

record() runs after every DayZ check: for each (mod, hash) it keeps when it was first and last
seen and on how many servers (mod_hashes). report() runs the test on Workshop updates seen
since tracking began (mod_updates.first_seen): did a hash first appear for that mod within
UPDATE_WINDOW_HOURS after the update? Verdict once MIN_UPDATES updates are settled:
"tracks_version" (≥ 80 % got a new hash), "fixed" (≤ 20 %), else "unclear".
Logged as LAUNCHERDB_MODHASH; full report at GET /v1/dayz/admin/mod-hashes (owner).
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from psycopg.rows import tuple_row

log = logging.getLogger(__name__)

UPDATE_WINDOW_HOURS = 24   # servers pick up a new version at their next restart
SETTLE_HOURS = 12          # an update younger than this is still pending (no new hash yet is not a "no")
MIN_UPDATES = 20

RECORD_SQL = """
INSERT INTO mod_hashes AS h (mod_id, hash, first_seen, last_seen, servers)
SELECT u.mod_id, u.hash, %(now)s, %(now)s, count(DISTINCT s.id)
FROM servers s
CROSS JOIN LATERAL unnest(s.mod_ids, s.mod_hashes) AS u(mod_id, hash)
WHERE s.mods_checked_at >= %(since)s AND s.mods_source = 'a2s'
  AND cardinality(s.mod_hashes) = cardinality(s.mod_ids)
  AND u.mod_id > 0 AND u.hash IS NOT NULL
GROUP BY u.mod_id, u.hash
ON CONFLICT (mod_id, hash) DO UPDATE SET last_seen = EXCLUDED.last_seen, servers = EXCLUDED.servers
"""


def record(conn, since: dt.datetime, now: dt.datetime | None = None) -> int:
    """Hashes from mod lists read since `since` (this check). Returns (mod, hash) pairs seen."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute(RECORD_SQL, {"since": since, "now": now})
        n = cur.rowcount
    conn.commit()
    return n


def report(conn, now: dt.datetime | None = None, examples: int = 0) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT min(first_seen) FROM mod_hashes")
        started = cur.fetchone()[0]
        if started is None:
            return {"verdict": "no data yet", "tracking_since": None}
        latest = now - dt.timedelta(hours=3)   # hashes seen in the last check or so
        cur.execute(
            """SELECT count(*) FILTER (WHERE n = 1), count(*) FILTER (WHERE n = 2), count(*) FILTER (WHERE n >= 3),
                      count(*)
               FROM (SELECT mod_id, count(*) AS n FROM mod_hashes WHERE last_seen >= %s GROUP BY mod_id) x""",
            (latest,))
        one, two, more, mods = cur.fetchone()
        cur.execute("""SELECT count(*) FROM (SELECT hash FROM mod_hashes WHERE last_seen >= %s
                       GROUP BY hash HAVING count(DISTINCT mod_id) > 1) x""", (latest,))
        shared = cur.fetchone()[0]
        # Workshop updates noticed after tracking began, on mods we have hashes for.
        cur.execute(
            """
            SELECT u.mod_id, u.updated_at, u.first_seen,
                   EXISTS (SELECT 1 FROM mod_hashes h WHERE h.mod_id = u.mod_id
                             AND h.first_seen > greatest(u.updated_at, %(started)s)
                             AND h.first_seen <= u.updated_at + make_interval(hours => %(win)s)) AS new_hash,
                   u.updated_at > %(now)s - make_interval(hours => %(settle)s) AS pending,
                   (SELECT max(h.servers) FROM mod_hashes h WHERE h.mod_id = u.mod_id) AS servers
            FROM mod_updates u
            WHERE u.updated_at > %(started)s
              AND EXISTS (SELECT 1 FROM mod_hashes h WHERE h.mod_id = u.mod_id AND h.first_seen <= u.updated_at)
            ORDER BY u.updated_at DESC
            """,
            {"started": started, "now": now, "win": UPDATE_WINDOW_HOURS, "settle": SETTLE_HOURS})
        rows = cur.fetchall()
    settled = [r for r in rows if not r[4] or r[3]]   # a new hash counts even while pending
    yes = sum(1 for r in settled if r[3])
    no = len(settled) - yes
    pending = len(rows) - len(settled)
    share = yes / len(settled) if settled else None
    if len(settled) < MIN_UPDATES:
        verdict = "collecting"
    elif share >= 0.8:
        verdict = "tracks_version"
    elif share <= 0.2:
        verdict = "fixed"
    else:
        verdict = "unclear"
    out = {
        "verdict": verdict,
        "tracking_since": started.isoformat(),
        "mods_now": mods, "mods_with_1_hash": one, "mods_with_2_hashes": two, "mods_with_3plus": more,
        "hashes_shared_by_several_mods": shared,
        "updates_seen": len(rows), "updates_settled": len(settled), "updates_pending": pending,
        "new_hash_after_update": yes, "no_new_hash_after_update": no,
        "share_with_new_hash": round(share, 3) if share is not None else None,
        "needs_updates": MIN_UPDATES,
    }
    if examples:
        out["examples"] = [
            {"mod_id": r[0], "workshop_updated": r[1].isoformat(), "new_hash": r[3], "pending": r[4],
             "servers": r[5]} for r in rows[:examples]]
    return out


def record_and_log(conn, since: dt.datetime) -> None:
    try:
        n = record(conn, since)
        rep = report(conn)
        log.info("LAUNCHERDB_MODHASH %s", json.dumps({"pairs_this_check": n, **rep}, separators=(",", ":")))
    except Exception:   # never let the experiment break a check
        conn.rollback()
        log.exception("Mod hash tracking failed")
