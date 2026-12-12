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

Result (12 Dec 2026): 715 of 754 settled updates (95 %) brought a new hash, so the hash follows
the version. refresh_current() uses that after every check:

  mod_current, one row per mod seen in this check, `basis` saying how sure we are:
    after_update   a hash first seen after the mod's latest Workshop update (an update we saw
                   happen, so after tracking began): that hash is the current version, and
                   servers on a hash first seen before the update are outdated
    update_pending the mod updated in the last 24 hours but no server shows a new hash yet
                   (servers pick it up at their next restart; nothing is flagged yet). After
                   24 hours with no new hash the update changed only the Workshop page.
    only           one hash on every server and no recent update: nothing to compare
    majority       several hashes, none known to be newer: the most used one is shown, but
                   no server is called outdated
  servers.mods_outdated: the mods each server (read by A2S in this check) runs in a version
  older than the Workshop's, in load order. Players whose launcher has the new version
  would get a version mismatch joining that server.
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


CURRENT_SQL = """
WITH start AS (SELECT min(first_seen) AS t FROM mod_hashes),
latest AS (SELECT mod_id, max(updated_at) AS u FROM mod_updates GROUP BY mod_id),
cand AS (
    SELECT h.mod_id, h.hash, h.servers, h.first_seen, la.u,
           (la.u IS NOT NULL AND la.u >= (SELECT t FROM start)) AS live_update,
           (la.u IS NOT NULL AND la.u >= (SELECT t FROM start) AND h.first_seen > la.u) AS after_update
    FROM mod_hashes h LEFT JOIN latest la USING (mod_id)
    WHERE h.last_seen >= %(seen)s
),
ranked AS (
    SELECT *, row_number() OVER (PARTITION BY mod_id ORDER BY after_update DESC, servers DESC, first_seen DESC) AS rn,
           bool_or(after_update) OVER (PARTITION BY mod_id) AS any_after,
           count(*) OVER (PARTITION BY mod_id) AS n,
           sum(servers) OVER (PARTITION BY mod_id) AS total
    FROM cand
)
INSERT INTO mod_current AS m (mod_id, hash, basis, latest_update, current_since, servers, other_servers, computed_at)
SELECT mod_id, CASE WHEN NOT pending THEN hash END,
       CASE WHEN any_after THEN 'after_update' WHEN pending THEN 'update_pending'
            WHEN n = 1 THEN 'only' ELSE 'majority' END,
       u, CASE WHEN NOT pending THEN first_seen END, servers, total - servers, %(now)s
FROM (SELECT *, (live_update AND NOT any_after
                 AND u > %(now)s - make_interval(hours => %(win)s)) AS pending FROM ranked) r
WHERE rn = 1
ON CONFLICT (mod_id) DO UPDATE SET hash = EXCLUDED.hash, basis = EXCLUDED.basis,
    latest_update = EXCLUDED.latest_update, current_since = EXCLUDED.current_since,
    servers = EXCLUDED.servers, other_servers = EXCLUDED.other_servers, computed_at = EXCLUDED.computed_at
"""

OUTDATED_SQL = """
WITH read AS (
    SELECT id FROM servers
    WHERE mods_checked_at >= %(since)s AND mods_source = 'a2s' AND cardinality(mod_hashes) = cardinality(mod_ids)
),
old AS (
    SELECT s.id, array_agg(u.mod_id ORDER BY u.ord) AS ids
    FROM servers s JOIN read r ON r.id = s.id
    CROSS JOIN LATERAL unnest(s.mod_ids, s.mod_hashes) WITH ORDINALITY AS u(mod_id, hash, ord)
    JOIN mod_current c ON c.mod_id = u.mod_id AND c.basis = 'after_update' AND u.hash <> c.hash
    JOIN mod_hashes h ON h.mod_id = u.mod_id AND h.hash = u.hash AND h.first_seen <= c.latest_update
    GROUP BY s.id
)
UPDATE servers s SET mods_outdated = old.ids
FROM read LEFT JOIN old ON old.id = read.id
WHERE s.id = read.id AND s.mods_outdated IS DISTINCT FROM old.ids
"""


def refresh_current(conn, since: dt.datetime, now: dt.datetime | None = None) -> tuple[int, int]:
    """mod_current for the mods seen in this check, then servers.mods_outdated for the servers
    read by A2S in it. Returns (servers with an outdated mod, outdated mod uses) in this check."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(CURRENT_SQL, {"seen": since, "now": now, "win": UPDATE_WINDOW_HOURS})
        cur.execute(OUTDATED_SQL, {"since": since})
        cur.execute("""SELECT count(*), coalesce(sum(cardinality(mods_outdated)), 0) FROM servers
                       WHERE mods_checked_at >= %s AND mods_outdated IS NOT NULL""", (since,))
        servers, uses = cur.fetchone()
    conn.commit()
    return servers, uses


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
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT basis, count(*), coalesce(sum(other_servers), 0) FROM mod_current GROUP BY basis")
        out["current_versions"] = {b: {"mods": n, "servers_on_other_hashes": o} for b, n, o in cur.fetchall()}
        cur.execute("""SELECT count(*), coalesce(sum(cardinality(mods_outdated)), 0) FROM servers
                       WHERE mods_outdated IS NOT NULL""")
        out["servers_with_outdated_mods"], out["outdated_mod_uses"] = cur.fetchone()
    if examples:
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("""SELECT u.mod_id, coalesce(m.title, m.name_on_servers), count(*) AS servers
                           FROM servers s CROSS JOIN LATERAL unnest(s.mods_outdated) AS u(mod_id)
                           LEFT JOIN mods m ON m.workshop_id = u.mod_id
                           GROUP BY 1, 2 ORDER BY 3 DESC LIMIT %s""", (examples,))
            out["most_outdated"] = [{"mod_id": a, "title": b, "servers": c} for a, b, c in cur.fetchall()]
        out["examples"] = [
            {"mod_id": r[0], "workshop_updated": r[1].isoformat(), "new_hash": r[3], "pending": r[4],
             "servers": r[5]} for r in rows[:examples]]
    return out


def record_and_log(conn, since: dt.datetime) -> None:
    try:
        n = record(conn, since)
        servers, uses = refresh_current(conn, since)
        rep = report(conn)
        log.info("LAUNCHERDB_MODHASH %s", json.dumps(
            {"pairs_this_check": n, "servers_with_outdated_mods": servers, "outdated_mod_uses": uses, **rep},
            separators=(",", ":")))
    except Exception:   # never let the experiment break a check
        conn.rollback()
        log.exception("Mod hash tracking failed")
