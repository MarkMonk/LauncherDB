"""Server restarts and restart schedules.

Every player-list entry says how long that player has been connected, and a restart
disconnects everyone. So when a busy server's longest-connected player joined after the
previous check, and a group of players all joined within minutes of each other, the
server restarted just before that group joined:

    restarted at ~= check time - longest connection

(players are usually back within a few minutes, so the estimate runs a few minutes late).
A check where a server didn't answer between two that did is kept too ('offline'), but
packet loss looks the same, so schedules use the player-list restarts only.

Schedules: most DayZ servers restart at fixed times every 2, 3, 4 or 6 hours. For each
server with enough restarts in the last week, the longest interval whose restart times
line up (within TOLERANCE minutes) is kept, with the time of day of the first restart
(UTC). Data from every-other restart still fits the longer interval, so the result can
read 4h for a 2h server that is busy only half the time; it settles as data builds up.
"""
from __future__ import annotations

import datetime as dt
import logging
import math

log = logging.getLogger(__name__)

MIN_LIST = 3            # players on the list at the restart-revealing check
MIN_PREVIOUS = 3        # players at the check before (who must all be gone)
GROUP_SHARE = 0.3       # share of the list that joined within 10 minutes of the first
MAX_GAP_HOURS = 3       # checks further apart than this aren't compared
INTERVALS = [120, 180, 240, 300, 360, 480, 720, 1440]   # minutes
TOLERANCE = 20          # minutes either side
MIN_EVENTS = 4
MIN_SHARE = 0.75
WINDOW_DAYS = 7

_DETECT_SQL = """
WITH c AS (
    SELECT server_id, checked_at, online, list_count, list_longest, list_first_group, list_verdict,
           lag(checked_at) OVER w AS prev_at,
           lag(online) OVER w AS prev_online,
           lag(coalesce(list_count, LEAST(a2s_players, steam_players))) OVER w AS prev_players,
           lead(online) OVER w AS next_online,
           lead(checked_at) OVER w AS next_at
    FROM player_checks
    WHERE checked_at > %(since)s - make_interval(hours => %(gap)s)
    WINDOW w AS (PARTITION BY server_id ORDER BY checked_at)
)
INSERT INTO server_restarts (server_id, detected_at, restarted_at, kind)
SELECT server_id, checked_at, checked_at - make_interval(secs => list_longest), 'sessions'
FROM c
WHERE checked_at > %(since)s
  AND list_count >= %(min_list)s AND list_verdict IS DISTINCT FROM 'fake'
  AND list_longest IS NOT NULL
  AND list_first_group >= GREATEST(%(min_list)s, %(share)s * list_count)
  AND prev_online AND prev_players >= %(min_prev)s
  AND prev_at > checked_at - make_interval(hours => %(gap)s)
  AND list_longest < extract(epoch FROM checked_at - prev_at) - 60
UNION ALL
SELECT server_id, checked_at, checked_at, 'offline'
FROM c
WHERE checked_at > %(since)s AND NOT online AND prev_online AND next_online
  AND prev_at > checked_at - make_interval(hours => %(gap)s)
  AND next_at < checked_at + make_interval(hours => %(gap)s)
ON CONFLICT (server_id, detected_at) DO NOTHING
"""


def detect(conn, since: dt.datetime) -> int:
    """Record restarts revealed by checks after `since`. Returns rows added."""
    with conn.cursor() as cur:
        cur.execute(_DETECT_SQL, {"since": since, "gap": MAX_GAP_HOURS, "min_list": MIN_LIST,
                                  "min_prev": MIN_PREVIOUS, "share": GROUP_SHARE})
        n = cur.rowcount
    conn.commit()
    return n


def _circ_dist(a: float, b: float, period: int) -> float:
    d = abs(a - b) % period
    return min(d, period - d)


def _circ_mean(values: list[float], period: int) -> float:
    s = sum(math.sin(2 * math.pi * v / period) for v in values)
    c = sum(math.cos(2 * math.pi * v / period) for v in values)
    return (math.degrees(math.atan2(s, c)) % 360) / 360 * period


def schedule(times: list[dt.datetime]) -> tuple[int, int, float] | None:
    """(every_minutes, first_restart_minute_of_day_utc, share_matching) or None."""
    if len(times) < MIN_EVENTS or max(times) - min(times) < dt.timedelta(hours=20):
        return None
    minutes = [t.hour * 60 + t.minute + t.second / 60 for t in times]
    best = None
    for every in INTERVALS:
        offs = [m % every for m in minutes]
        top_hits: list[float] = []
        for o in offs:
            hits = [x for x in offs if _circ_dist(x, o, every) <= TOLERANCE]
            if len(hits) > len(top_hits):
                top_hits = hits
        share = len(top_hits) / len(offs)
        if len(top_hits) >= MIN_EVENTS and share >= MIN_SHARE:
            if every == 1440 and len({t.date() for t in times}) < 3:
                continue
            centre = round(_circ_mean(top_hits, every)) % every
            best = (every, centre, round(share, 2))   # keep going: the longest fitting interval wins
    return best


def update_schedules(conn, now: dt.datetime) -> int:
    """Recompute every server's restart schedule from the last week. Returns servers with one."""
    since = now - dt.timedelta(days=WINDOW_DAYS)
    with conn.cursor() as cur:
        cur.execute("""SELECT server_id, array_agg(restarted_at ORDER BY restarted_at)
                       FROM server_restarts WHERE kind = 'sessions' AND restarted_at > %s
                       GROUP BY server_id HAVING count(*) >= %s""", (since, MIN_EVENTS))
        rows = []
        for sid, times in cur.fetchall():
            times = [t.astimezone(dt.timezone.utc) for t in times]
            s = schedule(times)
            if s:
                rows.append((s[0], s[1], s[2], len(times), now, sid))
        cur.execute("""UPDATE servers SET restart_every_min = NULL, restart_at_min = NULL,
                              restart_share = NULL, restart_events = NULL, restart_updated_at = %s
                       WHERE restart_every_min IS NOT NULL""", (now,))
        cur.executemany("""UPDATE servers SET restart_every_min = %s, restart_at_min = %s,
                                  restart_share = %s, restart_events = %s, restart_updated_at = %s
                           WHERE id = %s""", rows)
    conn.commit()
    return len(rows)


def next_restart(every_min: int, at_min: int, now: dt.datetime) -> dt.datetime:
    """Next scheduled restart after `now` (UTC)."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    m = (now - midnight).total_seconds() / 60
    k = math.floor((m - at_min) / every_min) + 1
    return midnight + dt.timedelta(minutes=at_min + k * every_min)


def run(conn, now: dt.datetime, lookback_hours: int = 8) -> None:
    n = detect(conn, now - dt.timedelta(hours=lookback_hours))
    s = update_schedules(conn, now)
    log.info("Restarts: %d new, %d servers with a restart schedule", n, s)
