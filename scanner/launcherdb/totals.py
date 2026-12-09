"""Totals for every check, kept permanently.

player_checks (one row per server per check) is trimmed after 90 days, which would lose
the shape of each day. check_totals keeps one small row per check for each server kind
(official / community / unknown), overall and per map and per country, so charts like
busiest hour, weekday against weekend, or growth since launch stay possible for ever.

Counts use the same rules as everything else: visible servers only (no farms, fake
networks or excluded names) and honest player counts. Rows written for checks from before
this table existed use today's exclusion flags.
"""
from __future__ import annotations

import datetime as dt
import logging

log = logging.getLogger(__name__)

_SQL = """
WITH b AS (
    SELECT CASE WHEN s.is_official THEN 'official' WHEN s.is_official IS FALSE THEN 'community'
                ELSE 'unknown' END AS kind,
           coalesce(s.map_name, 'unknown') AS map,
           coalesce(i.country, '??') AS country,
           c.online, c.a2s_players, c.steam_players, c.queue, c.rtt_ms,
           CASE WHEN c.list_verdict = 'confirmed' THEN c.a2s_players
                ELSE LEAST(coalesce(c.a2s_players, c.steam_players),
                           coalesce(c.steam_players, c.a2s_players)) END AS players
    FROM player_checks c
    JOIN servers s ON s.id = c.server_id
    LEFT JOIN ip_info i ON i.ip = s.ip
    WHERE c.checked_at = %(t)s AND s.excluded IS NULL
)
INSERT INTO check_totals (checked_at, kind, dim, value, servers, answered, with_players,
                          players, claimed_players, steam_players, queued, rtt_ms_avg)
SELECT %(t)s, kind, d.dim, d.value, count(*), count(*) FILTER (WHERE online),
       count(*) FILTER (WHERE coalesce(players, 0) > 0),
       coalesce(sum(players), 0), coalesce(sum(a2s_players), 0), coalesce(sum(steam_players), 0),
       coalesce(sum(queue), 0), round(avg(rtt_ms))
FROM b, LATERAL (VALUES ('all', ''), ('map', b.map), ('country', b.country)) AS d(dim, value)
GROUP BY kind, d.dim, d.value
ON CONFLICT (checked_at, kind, dim, value) DO UPDATE SET
    servers = EXCLUDED.servers, answered = EXCLUDED.answered, with_players = EXCLUDED.with_players,
    players = EXCLUDED.players, claimed_players = EXCLUDED.claimed_players,
    steam_players = EXCLUDED.steam_players, queued = EXCLUDED.queued, rtt_ms_avg = EXCLUDED.rtt_ms_avg
"""


def record(conn, checked_at: dt.datetime) -> int:
    with conn.cursor() as cur:
        cur.execute(_SQL, {"t": checked_at})
        n = cur.rowcount
    conn.commit()
    return n


def backfill(conn) -> int:
    """Write totals for stored checks that have none yet. Returns checks filled."""
    with conn.cursor() as cur:
        cur.execute("""SELECT DISTINCT checked_at FROM player_checks
                       EXCEPT SELECT DISTINCT checked_at FROM check_totals ORDER BY 1""")
        times = [r[0] for r in cur.fetchall()]
    # a lone row (one server re-checked by hand) is not a check
    filled = 0
    for t in times:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM player_checks WHERE checked_at = %s", (t,))
            if cur.fetchone()[0] < 100:
                continue
        record(conn, t)
        filled += 1
    return filled
