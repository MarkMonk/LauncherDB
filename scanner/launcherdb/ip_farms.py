"""Empty server farms on one IP (DayZ).

Some operators run about 20 servers per IP with made-up names on a few templates ("Endhira
|X15LOOT|TRADER|BOATS|HELIS|EVENTS") that never have a single player. They answer server queries
like real servers, so the Steam-list farm check (farms.py) and the network check (networks.py,
whole ASNs) miss them, and they reached the launcher feed: about 430 servers on 23 IPs in Dec 2026.

An IP is flagged when, with at least MIN_HISTORY_HOURS of our checks to go on:
  - it has at least MIN_SERVERS servers listed in the last 24 hours, and
  - not one of them had a real player in the last WINDOW_DAYS (the honest count, as in
    networks.py, and servers.last_populated as a second source).

Its servers are marked excluded = 'empty_ip_farm' (kept, hidden from the feed, stats and reports).
Re-evaluated after every analysis: as soon as any server on the IP gets a player, the IP is
unflagged and its servers come back. Servers marked 'genuine' by hand are never excluded.
A busy host with many dead customer servers on one IP is caught too: those servers are empty
for a week either way, and the IP returns the moment one of them has players.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

from . import db

log = logging.getLogger(__name__)

MIN_SERVERS = 12
WINDOW_DAYS = 7
MIN_HISTORY_HOURS = 72
TAG = "empty_ip_farm"

_SQL = """
WITH srv AS (
    SELECT s.id, host(s.ip) AS ip, s.excluded, s.override, s.last_populated
    FROM servers s
    WHERE s.last_seen > %(now)s - interval '24 hours'
      AND (s.excluded IS NULL OR s.excluded = %(tag)s)
),
chk AS (
    SELECT server_id,
           max(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                    ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players))
               END) AS peak
    FROM player_checks
    WHERE checked_at > %(now)s - make_interval(days => %(days)s)
    GROUP BY server_id
)
SELECT srv.id, srv.ip, srv.excluded, srv.override,
       coalesce(chk.peak, 0) > 0 OR coalesce(srv.last_populated > %(now)s - make_interval(days => %(days)s), false)
FROM srv LEFT JOIN chk ON chk.server_id = srv.id
"""


def evaluate(conn, now: dt.datetime | None = None) -> dict:
    """Flag / unflag IPs and update server exclusions. Returns a short summary."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute("SELECT min(checked_at) FROM player_checks WHERE checked_at > %s - make_interval(days => %s)",
                    (now, WINDOW_DAYS))
        first = cur.fetchone()[0]
        cur.execute(_SQL, {"now": now, "days": WINDOW_DAYS, "tag": TAG})
        rows = cur.fetchall()
    enough = first is not None and first < now - dt.timedelta(hours=MIN_HISTORY_HOURS)

    ips: dict[str, list] = defaultdict(list)
    for sid, ip, excluded, override, had_players in rows:
        ips[ip].append((sid, excluded, override, had_players))
    flagged = {ip for ip, srv in ips.items()
               if enough and len(srv) >= MIN_SERVERS and not any(h for *_, h in srv)}

    to_exclude, to_restore = [], []
    for ip, srv in ips.items():
        for sid, excluded, override, _h in srv:
            want = ip in flagged and override != "genuine"
            if want and excluded is None:
                to_exclude.append(sid)
            elif not want and excluded == TAG:
                to_restore.append(sid)
    with conn.cursor() as cur:
        if to_exclude:
            cur.execute("UPDATE servers SET excluded = %s WHERE id = ANY(%s)", (TAG, to_exclude))
        if to_restore:
            cur.execute("UPDATE servers SET excluded = NULL WHERE id = ANY(%s)", (to_restore,))
        # servers that stopped being listed keep their mark; count only what is current
        cur.execute("SELECT count(*) FROM servers WHERE excluded = %s", (TAG,))
        hidden = cur.fetchone()[0]
    conn.commit()
    summary = {"enough_history": enough, "ips_flagged": len(flagged),
               "servers_on_them": sum(len(ips[ip]) for ip in flagged), "servers_hidden": hidden,
               "excluded_now": len(to_exclude), "restored_now": len(to_restore)}
    db.meta_set(conn, "empty_ip_farms", ",".join(sorted(flagged)))
    if flagged or to_restore:
        log.info("Empty IP farms: %s", summary)
    return summary
