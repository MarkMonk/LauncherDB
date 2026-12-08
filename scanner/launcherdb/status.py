"""Compact status summary, written to the log as one JSON line.

The temporary dashboard reads container logs through the Hostinger API, so this
line is how it sees what is in the database without opening any port.
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
import logging

from . import db

log = logging.getLogger("launcherdb.status")
MARKER = "LAUNCHERDB_STATUS "


def _rows(cur, sql, params=()):
    cur.execute(sql, params)
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _jsonable(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, Decimal):   # numeric results such as round(avg(...)) or sum(bigint)
        return int(v) if v == v.to_integral_value() else float(v)
    return str(v)                # never hand an unknown object back to json (it reports a loop)


def collect() -> dict:
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            totals = _rows(cur, """
                SELECT count(*)                                                    AS servers_known,
                       count(*) FILTER (WHERE last_seen > now() - interval '24 hours')     AS listed_24h,
                       count(*) FILTER (WHERE last_answered > now() - interval '24 hours') AS answered_24h,
                       (SELECT count(*) FROM mods)                                 AS mods_known,
                       (SELECT count(*) FROM mods WHERE status = 'removed')        AS mods_removed,
                       (SELECT count(*) FROM servers WHERE excluded IS NOT NULL)   AS excluded
                FROM servers WHERE excluded IS NULL
            """)[0]

            latest = _rows(cur, """
                WITH last AS (SELECT max(checked_at) AS t FROM player_checks)
                SELECT (SELECT t FROM last)                     AS checked_at,
                       count(*)                                 AS servers,
                       count(*) FILTER (WHERE online)           AS online,
                       coalesce(sum(a2s_players), 0)            AS a2s_players,
                       coalesce(sum(steam_players), 0)          AS steam_players,
                       count(*) FILTER (WHERE online AND a2s_players IS NOT NULL
                                        AND steam_players > a2s_players + 10) AS steam_higher_by_10
                FROM player_checks WHERE checked_at = (SELECT t FROM last)
            """)[0]

            runs = _rows(cur, """
                SELECT id, kind, started_at, finished_at, servers_listed, servers_answered,
                       rules_decoded, dzsa_used, mods_fetched, error
                FROM scan_runs ORDER BY id DESC LIMIT 8
            """)

            days = _rows(cur, """
                SELECT date, servers_listed, servers_answered, mod_lists_a2s, mod_lists_dzsa,
                       steam_listed_players, a2s_players, steam_total_players,
                       farm_ips, farm_listings, excluded_listings
                FROM daily_stats ORDER BY date DESC LIMIT 14
            """)

            top_mods = _rows(cur, """
                WITH d AS (SELECT max(date) AS date FROM server_mods)
                SELECT m.workshop_id, coalesce(m.title, m.name_on_servers) AS title,
                       count(*) AS servers, m.subscribers, m.file_size
                FROM server_mods sm JOIN mods m ON m.workshop_id = sm.mod_id
                WHERE sm.date = (SELECT date FROM d)
                  AND sm.server_id NOT IN (SELECT id FROM servers WHERE excluded IS NOT NULL)
                GROUP BY m.workshop_id ORDER BY servers DESC LIMIT 15
            """)

            maps = _rows(cur, """
                SELECT coalesce(map_name, nullif(map, ''), 'unknown') AS map, count(*) AS servers
                FROM servers WHERE last_seen > now() - interval '24 hours' AND excluded IS NULL
                GROUP BY 1 ORDER BY 2 DESC LIMIT 12
            """)

            persp = _rows(cur, """
                SELECT coalesce(perspective, 'unknown') AS perspective, count(*) AS servers
                FROM server_snapshots WHERE date = (SELECT max(date) FROM server_snapshots)
                  AND server_id NOT IN (SELECT id FROM servers WHERE excluded IS NOT NULL)
                GROUP BY 1 ORDER BY 2 DESC
            """)
            kinds = _rows(cur, """
                SELECT count(*) FILTER (WHERE official)                AS official,
                       count(*) FILTER (WHERE official IS FALSE)       AS community,
                       count(*) FILTER (WHERE modded)                  AS modded,
                       count(*) FILTER (WHERE battleye IS FALSE)       AS no_battleye,
                       count(*) FILTER (WHERE queue_peak > 0)          AS had_queue,
                       count(*) FILTER (WHERE time_accel > 1)          AS faster_days
                FROM server_snapshots WHERE date = (SELECT max(date) FROM server_snapshots)
                  AND server_id NOT IN (SELECT id FROM servers WHERE excluded IS NOT NULL)
            """)[0]
            trust = _rows(cur, """
                SELECT count(*) FILTER (WHERE trust_score >= 80)               AS score_80_plus,
                       count(*) FILTER (WHERE trust_score BETWEEN 50 AND 79)   AS score_50_79,
                       count(*) FILTER (WHERE trust_score BETWEEN 20 AND 49)   AS score_20_49,
                       count(*) FILTER (WHERE trust_score < 20)                AS score_0_19,
                       count(*) FILTER (WHERE main_server_id IS NOT NULL)      AS duplicates,
                       count(*) FILTER (WHERE override IS NOT NULL)            AS overrides,
                       max(trust_updated_at)                                   AS updated_at
                FROM servers WHERE last_seen > now() - interval '24 hours' AND excluded IS NULL
            """)[0]
            trust["reasons"] = _rows(cur, """
                SELECT r->>'code' AS code, count(*) AS servers
                FROM servers, jsonb_array_elements(coalesce(trust_reasons, '[]')) r
                WHERE last_seen > now() - interval '24 hours' AND excluded IS NULL
                GROUP BY 1 ORDER BY 2 DESC
            """)
            trust["duplicate_methods"] = _rows(cur, """
                SELECT method, count(*) AS servers, round(avg(confidence)) AS confidence
                FROM server_links GROUP BY 1 ORDER BY 2 DESC
            """)
            farm_totals = _rows(cur, """
                SELECT count(*) AS farm_ips, coalesce(sum(listings), 0) AS farm_listings,
                       coalesce(sum(han_names), 0) AS han_names,
                       coalesce(sum(kana_names), 0) AS kana_names,
                       coalesce(sum(hangul_names), 0) AS hangul_names,
                       coalesce(sum(sample_answered), 0) AS sample_answered,
                       coalesce(sum(sample_queried), 0) AS sample_queried
                FROM farms WHERE last_seen > now() - interval '24 hours'
            """)[0]
            farm_totals["top"] = _rows(cur, """
                SELECT host(ip) AS ip, listings, maps, han_names, sample_answered, sample_queried,
                       name_samples[1:2] AS names
                FROM farms WHERE last_seen > now() - interval '24 hours'
                ORDER BY listings DESC LIMIT 10
            """)
            farm_totals["networks"] = _rows(cur, """
                SELECT host(network(set_masklen(ip, 24))) || '/24' AS network,
                       count(*) AS ips, sum(listings) AS listings
                FROM farms WHERE last_seen > now() - interval '24 hours' AND family(ip) = 4
                GROUP BY 1 ORDER BY 3 DESC LIMIT 10
            """)
            names = _rows(cur, r"""
                SELECT count(*) FILTER (WHERE current_name ~ '[぀-ヿ]')       AS kana,
                       count(*) FILTER (WHERE current_name ~ '[가-힯]')       AS hangul,
                       count(*) FILTER (WHERE current_name ~ '[㐀-䶿一-鿿豈-﫿]'
                                        AND current_name !~ '[぀-ヿ가-힯]') AS han,
                       count(*) AS servers
                FROM servers WHERE last_seen > now() - interval '24 hours'
            """)[0]
    finally:
        conn.close()

    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc),
        "totals": totals, "latest_check": latest, "runs": runs, "days": days,
        "top_mods": top_mods, "maps": maps, "perspective": persp, "kinds": kinds, "trust": trust,
        "farms": farm_totals, "real_server_name_scripts": names,
    }
    return json.loads(json.dumps(data, default=_jsonable))


def log_status() -> None:
    try:
        log.info(MARKER + json.dumps(collect(), separators=(",", ":")))
    except Exception:  # noqa: BLE001 - status must never break scanning
        log.exception("Could not build status summary")
