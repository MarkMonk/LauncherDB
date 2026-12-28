"""server_current: the latest state of every visible server, for the API.

Rebuilt after every check (and at start-up) in one transaction, so readers always see a
complete set. Visible means what every public figure uses: not a farm listing, fake network
or excluded name (excluded IS NULL), not a duplicate of another listing (main_server_id IS
NULL), not overridden as fake, and listed at the latest check. Player counts are the honest
ones (see playerlist.honest_count).
"""
from __future__ import annotations

import datetime as dt
import logging

log = logging.getLogger(__name__)

_SQL = """
WITH t AS (SELECT %(t)s::timestamptz AS t),
mods AS (
    SELECT server_id, cardinality(mod_ids) AS n FROM server_mod_lists
    WHERE mod_ids <> '{}' AND to_date = (SELECT max(to_date) FROM server_mod_lists WHERE mod_ids <> '{}')
),
week AS (
    SELECT server_id, sum(players_sum)::real / nullif(sum(checks), 0) AS avg
    FROM server_snapshots WHERE date > (SELECT t FROM t)::date - 7 GROUP BY server_id
)
INSERT INTO server_current
SELECT s.id, c.checked_at, s.current_name, s.ip, s.game_port, s.query_port,
       coalesce(s.map_name, s.map), s.version, c.online,
       CASE WHEN c.list_verdict = 'confirmed' THEN c.a2s_players
            ELSE LEAST(coalesce(c.a2s_players, c.steam_players), coalesce(c.steam_players, c.a2s_players)) END,
       coalesce(c.max_players, sn.max_players), c.queue,
       s.is_official, sn.modded, sn.perspective, sn.password,
       i.country, s.tags, s.trust_score,
       s.wipe_date, s.wiped_at, s.restart_every_min, s.restart_at_min, s.discord, s.first_seen,
       c.rtt_ms, coalesce(cardinality(s.mod_ids), m.n), sn.players_peak, w.avg, s.settings,
       s.map, c.game_time, sn.battleye, s.mod_ids, s.dlcs, s.mods_checked_at, s.mods_changed_at,
       s.last_populated, s.mods_outdated, s.typical_players, s.list_info,
       s.next_wipe_at, s.next_wipe_from
FROM player_checks c
JOIN servers s ON s.id = c.server_id
LEFT JOIN server_snapshots sn ON sn.server_id = s.id AND sn.date = (SELECT t FROM t)::date
LEFT JOIN ip_info i ON i.ip = s.ip
LEFT JOIN mods m ON m.server_id = s.id
LEFT JOIN week w ON w.server_id = s.id
WHERE c.checked_at = (SELECT t FROM t)
  AND s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'
"""


def refresh(conn, checked_at: dt.datetime | None = None) -> int:
    """Rebuild server_current from the check at `checked_at` (default: the latest)."""
    with conn.cursor() as cur:
        if checked_at is None:
            cur.execute("SELECT max(checked_at) FROM player_checks")
            checked_at = cur.fetchone()[0]
            if checked_at is None:
                return 0
        cur.execute("DELETE FROM server_current")
        cur.execute(_SQL, {"t": checked_at})
        n = cur.rowcount
    conn.commit()
    return n
