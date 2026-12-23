"""Made-up player counts on SCUM servers (its master list has only a number to go on).

Measured 22 Dec 2026 on the 93 servers that ever reach 20 players: on real servers no single
player count made up more than 13% of the checks with players; on six it made up 85-100% (128, 125
or 25 players day and night, for up to 12 days), and one of those claimed 128 players on 10 slots.

Over the last WINDOW_DAYS days, looking only at checks where it shows players, a server is marked
servers.excluded = 'flat_count' when either:
  - over_slots: it shows more players than it has slots in OVER_SHARE+ of them (MIN_OVER_CHECKS+), or
  - flat: it averages MIN_PLAYERS+, and one exact number makes up FLAT_SHARE+ of at least
    MIN_CHECKS checks that span MIN_SPAN_HOURS+, or
  - steady: in the last STEADY_HOURS it peaked at STEADY_PLAYERS+ and never fell below STEADY_SHARE
    of that peak, day or night (23 Dec 2026: one server never went under 78%; of the other eight
    with 50+ players the steadiest went down to 30%).
Marked servers leave the feed, charts, stats and reports; their checks are still stored. Checked
again after every check: once the numbers move normally the server comes back by itself (within
about half the window). Servers marked 'genuine' by hand are never excluded.
"""
from __future__ import annotations

import datetime as dt
import logging

log = logging.getLogger(__name__)

TAG = "flat_count"
WINDOW_DAYS = 7
MIN_PLAYERS = 20
FLAT_SHARE = 0.5
MIN_CHECKS = 20
MIN_SPAN_HOURS = 48
OVER_SHARE = 0.5
MIN_OVER_CHECKS = 3
STEADY_HOURS = 48
STEADY_PLAYERS = 50
STEADY_SHARE = 0.75
STEADY_MIN_SPAN_HOURS = 42    # of the 48, so a new server has to be watched for two nights

_SQL = """
WITH c AS (
    SELECT server_id, checked_at, max_players,
           LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) AS p
    FROM player_checks
    WHERE checked_at > %(now)s - make_interval(days => %(days)s) AND checked_at <= %(now)s AND online
),
g AS (
    SELECT server_id, count(*) AS checks, avg(p)::float AS avg, min(p) AS low, max(p) AS high,
           mode() WITHIN GROUP (ORDER BY p) AS usual, max(max_players) AS slots,
           extract(epoch FROM max(checked_at) - min(checked_at))::float / 3600 AS span_h,
           count(*) FILTER (WHERE max_players > 0 AND p > max_players) AS over
    FROM c WHERE p > 0 GROUP BY server_id
),
st AS (
    SELECT server_id, min(p) AS low, max(p) AS high FROM c
    WHERE checked_at > %(now)s - make_interval(hours => %(st_hours)s)
    GROUP BY server_id
    HAVING max(p) >= %(st_players)s AND min(p) >= %(st_share)s * max(p) AND count(*) >= %(min_checks)s
       AND extract(epoch FROM max(checked_at) - min(checked_at)) / 3600 >= %(st_span)s
),
f AS (
    SELECT g.*, (SELECT count(*) FROM c WHERE c.server_id = g.server_id AND c.p = g.usual)::float / g.checks AS share
    FROM g WHERE g.avg >= %(min_players)s OR g.over > 0
)
SELECT s.id, host(s.ip) || ':' || s.game_port, s.current_name, f.slots, f.usual, round(f.share::numeric, 2)::float,
       f.checks, f.over >= %(min_over)s AND f.over >= %(over_share)s * f.checks AS over_slots,
       st.low, st.high
FROM f JOIN servers s ON s.id = f.server_id LEFT JOIN st ON st.server_id = f.server_id
WHERE s.override IS DISTINCT FROM 'genuine'
  AND ((f.over >= %(min_over)s AND f.over >= %(over_share)s * f.checks)
       OR (f.avg >= %(min_players)s AND f.share >= %(flat_share)s AND f.checks >= %(min_checks)s
           AND f.span_h >= %(min_span)s)
       OR st.server_id IS NOT NULL)
ORDER BY f.avg DESC
"""


def find(cur, now: dt.datetime) -> list[tuple]:
    cur.execute(_SQL, {"now": now, "days": WINDOW_DAYS, "min_players": MIN_PLAYERS, "flat_share": FLAT_SHARE,
                       "min_checks": MIN_CHECKS, "min_span": MIN_SPAN_HOURS, "over_share": OVER_SHARE,
                       "min_over": MIN_OVER_CHECKS, "st_hours": STEADY_HOURS, "st_players": STEADY_PLAYERS,
                       "st_share": STEADY_SHARE, "st_span": STEADY_MIN_SPAN_HOURS})
    return cur.fetchall()


def evaluate(conn, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        rows = find(cur, now)
        want = [r[0] for r in rows]
        cur.execute("UPDATE servers SET excluded = %s WHERE id = ANY(%s) AND excluded IS NULL", (TAG, want))
        new = cur.rowcount
        cur.execute("""UPDATE servers SET excluded = NULL WHERE excluded = %s AND NOT id = ANY(%s)
                       RETURNING current_name""", (TAG, want))
        back = [r[0] for r in cur.fetchall()]
    conn.commit()
    out = {"marked": len(want), "newly_marked": new, "restored": len(back)}
    if rows or back:
        log.info("Flat player counts: %s %s%s", out,
                 [{"address": a, "name": (n or "")[:40], "slots": sl, "usual": u, "share": sh, "checks": c,
                   "over_slots": o, "never_empty": [lo, hi] if hi else None} for _, a, n, sl, u, sh, c, o, lo, hi in rows],
                 f" restored: {back}" if back else "")
    return out
