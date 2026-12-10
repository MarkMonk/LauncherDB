"""Network-level fake detection.

Some fake-server operators spread their listings thinly across many IPs, below the per-IP
farm threshold, so each IP looks ordinary. Seen as a whole network (one ASN from the hosting
lookup), they stand out: hundreds of listed servers and not one real player all day.

A network is flagged when, over the last 24 hours:
  - it has at least NETWORK_MIN_SERVERS listed servers,
  - at most NETWORK_MAX_ACTIVE_SHARE of them had any real player (the honest count: the
    server's own figure only if its player list confirmed it, else the lower of its own and
    Steam's), and
  - there were at least NETWORK_MIN_CHECKS checks in that window, so one quiet night can't
    flag a network.

Empty servers on a flagged network are marked excluded = 'fake_network' (kept, hidden from
analysis and stats). Servers there that did have real players stay visible but get the trust
reason `on_fake_network`. Everything is re-evaluated after every check: a network that starts
showing players is unflagged and its servers come back. Networks in NETWORK_ALLOWLIST (ASNs)
and servers marked 'genuine' by hand are never excluded.
"""
from __future__ import annotations

import datetime as dt
import logging

from . import config

log = logging.getLogger(__name__)

_SQL = """
WITH srv AS (
    SELECT s.id, s.excluded, s.override, i.asn, i.as_name
    FROM servers s JOIN ip_info i ON i.ip = s.ip
    WHERE s.game = %(game)s AND i.asn IS NOT NULL
      AND s.last_seen > %(now)s - interval '24 hours'
      AND (s.excluded IS NULL OR s.excluded = 'fake_network')
),
chk AS (
    SELECT server_id,
           max(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                    ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players))
               END) AS peak
    FROM player_checks
    WHERE checked_at > %(now)s - interval '24 hours'
    GROUP BY server_id
)
SELECT srv.id, srv.excluded, srv.override, srv.asn, srv.as_name, coalesce(chk.peak, 0)
FROM srv LEFT JOIN chk ON chk.server_id = srv.id
"""


def _checks_in_window(cur, now: dt.datetime) -> int:
    cur.execute("SELECT count(DISTINCT checked_at) FROM player_checks WHERE checked_at > %s - interval '24 hours'",
                (now,))
    return cur.fetchone()[0]


def evaluate(conn, now: dt.datetime | None = None) -> dict:
    """Flag / unflag networks and update server exclusions. Returns a short summary."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        checks = _checks_in_window(cur, now)
        cur.execute(_SQL, {"now": now, "game": config.GAME})
        rows = cur.fetchall()

    nets: dict[int, dict] = {}
    for sid, excluded, override, asn, as_name, peak in rows:
        n = nets.setdefault(asn, {"name": as_name, "servers": 0, "active": 0, "players": 0, "rows": []})
        n["servers"] += 1
        n["players"] += peak or 0
        if peak:
            n["active"] += 1
        n["rows"].append((sid, excluded, override, peak))

    enough_data = checks >= config.NETWORK_MIN_CHECKS
    flagged = {
        asn for asn, n in nets.items()
        if enough_data
        and asn not in config.NETWORK_ALLOWLIST
        and n["servers"] >= config.NETWORK_MIN_SERVERS
        and n["active"] <= config.NETWORK_MAX_ACTIVE_SHARE * n["servers"]
    }

    to_exclude, to_restore = [], []
    for asn, n in nets.items():
        for sid, excluded, override, peak in n["rows"]:
            want = asn in flagged and not peak and override != "genuine"
            if want and excluded is None:
                to_exclude.append(sid)
            elif not want and excluded == "fake_network":
                to_restore.append(sid)

    with conn.cursor() as cur:
        if to_exclude:
            cur.execute("UPDATE servers SET excluded = 'fake_network' WHERE id = ANY(%s)", (to_exclude,))
        if to_restore:
            cur.execute("UPDATE servers SET excluded = NULL WHERE id = ANY(%s)", (to_restore,))
        cur.executemany(
            """
            INSERT INTO fake_networks (asn, as_name, servers, active_servers, players_peak_sum,
                                       first_flagged, last_flagged, flagged)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (asn) DO UPDATE SET
                as_name = EXCLUDED.as_name, servers = EXCLUDED.servers,
                active_servers = EXCLUDED.active_servers, players_peak_sum = EXCLUDED.players_peak_sum,
                last_flagged = CASE WHEN EXCLUDED.flagged THEN EXCLUDED.last_flagged ELSE fake_networks.last_flagged END,
                flagged = EXCLUDED.flagged
            """,
            [(asn, n["name"], n["servers"], n["active"], n["players"], now, now, True)
             for asn, n in nets.items() if asn in flagged],
        )
        # networks flagged before that no longer qualify
        cur.execute("UPDATE fake_networks SET flagged = false WHERE flagged AND NOT (asn = ANY(%s))",
                    (list(flagged),))
    conn.commit()

    summary = {"checks_24h": checks, "enough_data": enough_data, "networks_flagged": len(flagged),
               "servers_excluded": len(to_exclude), "servers_restored": len(to_restore)}
    if flagged or to_restore:
        log.info("Network check: %s", summary)
    return summary


def flagged_asns(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT asn FROM fake_networks WHERE flagged")
        return {r[0] for r in cur.fetchall()}
