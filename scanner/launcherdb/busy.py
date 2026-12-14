"""Typical players through the day, per server: when is it busy?

For every server checked in the last WINDOW_DAYS, the honest player count of each check is put in
a 2-hour slot of the day (UTC: slot 0 = 00:00-01:59, ..., slot 11 = 22:00-23:59), and the median
per slot is kept in servers.typical_players (12 numbers, UTC). Only from our own checks (DayZ
checks every 2 hours, so each slot gets one or two checks a day); BattleMetrics history is
owner-only and not used here. A slot with fewer than MIN_SAMPLES checks is NULL, and a server
that never had players in the window gets NULL as a whole.

Runs once a day after the full scan, and at start-up when the last run is over a day old.
"""
from __future__ import annotations

import datetime as dt
import logging

from . import db

log = logging.getLogger(__name__)

WINDOW_DAYS = 14
MIN_SAMPLES = 3
SLOTS = 12
CAP = 10000   # one server can count for at most this many players (garbage guard, as in totals)

UPDATE_SQL = """
WITH c AS (
    SELECT server_id,
           (extract(hour FROM checked_at AT TIME ZONE 'UTC')::int / 2) AS slot,
           LEAST(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                      ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END,
                 %(cap)s) AS p
    FROM player_checks
    WHERE checked_at > %(now)s - make_interval(days => %(days)s) AND online
),
s AS (
    SELECT server_id, slot, round(percentile_cont(0.5) WITHIN GROUP (ORDER BY p))::int AS med
    FROM c WHERE p IS NOT NULL GROUP BY server_id, slot HAVING count(*) >= %(min)s
),
a AS (
    SELECT s.server_id, array_agg(s2.med ORDER BY g.slot) AS arr
    FROM (SELECT DISTINCT server_id FROM s WHERE med > 0) s
    CROSS JOIN generate_series(0, %(slots)s - 1) AS g(slot)
    LEFT JOIN s AS s2 ON s2.server_id = s.server_id AND s2.slot = g.slot
    GROUP BY s.server_id
)
UPDATE servers v SET typical_players = a.arr
FROM (SELECT id FROM servers) x LEFT JOIN a ON a.server_id = x.id
WHERE v.id = x.id AND v.typical_players IS DISTINCT FROM a.arr
"""


def update(conn, now: dt.datetime | None = None) -> int:
    """Recompute typical players for every server; returns how many rows changed."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute(UPDATE_SQL, {"now": now, "days": WINDOW_DAYS, "min": MIN_SAMPLES, "slots": SLOTS, "cap": CAP})
        n = cur.rowcount
    conn.commit()
    db.meta_set(conn, "busy_hours_at", now.isoformat())
    return n


def due(conn, now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    last = db.meta_get(conn, "busy_hours_at")
    return not last or dt.datetime.fromisoformat(last) < now - dt.timedelta(hours=23)


def busiest_hour_utc(typical: list[int | None] | None) -> int | None:
    """Start hour (UTC) of the busiest 2-hour slot, or None."""
    if not typical:
        return None
    vals = [(v, i) for i, v in enumerate(typical) if v]
    return max(vals)[1] * 2 if vals else None
