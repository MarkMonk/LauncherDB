"""Compact status summary, written to the log as one JSON line.

The temporary dashboard reads container logs through the Hostinger API, so this
line is how it sees what is in the database without opening any port.
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
import logging
import os

from . import config, db

log = logging.getLogger("launcherdb.status")
MARKER = "LAUNCHERDB_STATUS "   # Rust and other games: LAUNCHERDB_STATUS_<GAME>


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


def _hosting(cur) -> dict:
    """Servers per hosting provider / network / country (real, non-excluded, last 24h)."""
    h = {}
    base = """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks),
        real AS (
            SELECT s.id, i.provider, i.provider_kind, i.as_name, i.country,
                   CASE WHEN c.list_verdict = 'confirmed' THEN c.a2s_players
                        ELSE LEAST(coalesce(c.a2s_players, c.steam_players),
                                   coalesce(c.steam_players, c.a2s_players)) END AS players
            FROM servers s
            LEFT JOIN ip_info i ON i.ip = s.ip
            LEFT JOIN player_checks c ON c.server_id = s.id AND c.checked_at = (SELECT t FROM t)
            WHERE s.excluded IS NULL AND s.last_seen > now() - interval '24 hours'
        )
    """
    # Real players by server kind at the latest check (honest counts, visible servers only).
    h["players_by_kind"] = _rows(cur, base + """
        SELECT CASE WHEN s.is_official THEN 'official'
                    WHEN s.is_official IS FALSE THEN 'community'
                    ELSE 'unknown' END AS kind,
               count(*) AS servers,
               count(*) FILTER (WHERE coalesce(r.players, 0) > 0) AS servers_with_players,
               coalesce(sum(r.players), 0) AS players,
               max(r.players) AS busiest_server
        FROM real r JOIN servers s ON s.id = r.id
        GROUP BY 1 ORDER BY 4 DESC
    """)
    h["players_by_kind_and_perspective"] = _rows(cur, base + """,
        p AS (SELECT DISTINCT ON (server_id) server_id, perspective, modded FROM server_snapshots
              ORDER BY server_id, date DESC)
        SELECT CASE WHEN s.is_official THEN 'official' ELSE 'community' END AS kind,
               coalesce(p.perspective, '?') AS perspective,
               CASE WHEN p.modded THEN 'modded' WHEN p.modded IS FALSE THEN 'vanilla' ELSE '?' END AS mods,
               count(*) AS servers, coalesce(sum(r.players), 0) AS players
        FROM real r JOIN servers s ON s.id = r.id LEFT JOIN p ON p.server_id = r.id
        GROUP BY 1, 2, 3 ORDER BY 5 DESC
    """)
    h["coverage"] = _rows(cur, base + """
        SELECT count(*) AS servers, count(as_name) AS looked_up, count(provider) AS provider_known FROM real
    """)[0]
    h["providers"] = _rows(cur, base + """
        SELECT coalesce(provider, 'Other: ' || coalesce(as_name, 'not looked up')) AS provider,
               max(provider_kind) AS kind, count(*) AS servers, coalesce(sum(players), 0) AS players
        FROM real GROUP BY 1 ORDER BY 3 DESC LIMIT 25
    """)
    h["unmapped_networks"] = _rows(cur, base + """
        SELECT as_name, count(*) AS servers FROM real
        WHERE provider IS NULL AND as_name IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 25
    """)
    h["countries"] = _rows(cur, base + """
        SELECT coalesce(country, '?') AS country, count(*) AS servers, coalesce(sum(players), 0) AS players
        FROM real GROUP BY 1 ORDER BY 2 DESC LIMIT 15
    """)
    h["block_coverage"] = _rows(cur, """
        SELECT count(*) AS ips, count(block_handle) AS with_block,
               count(*) FILTER (WHERE block_looked_up_at IS NOT NULL AND block_handle IS NULL) AS no_record,
               (SELECT count(*) FROM ip_blocks) AS blocks_cached
        FROM ip_info
    """)[0]
    # Blocks whose registered holder differs from the network owner: likely resellers / game
    # hosts inside a bigger network. Candidates for the provider table.
    h["reseller_candidates"] = _rows(cur, base + """,
        rb AS (
            SELECT r.id, r.players, b.org_name, b.netname, b.cidr, i.as_name, i.provider
            FROM real r JOIN servers s ON s.id = r.id
            JOIN ip_info i ON i.ip = s.ip JOIN ip_blocks b ON b.handle = i.block_handle
        )
        SELECT coalesce(org_name, netname) AS block_holder, max(netname) AS netname,
               max(org_name) AS registered_org,
               max(as_name) AS inside_network, max(provider) AS provider_now,
               count(*) AS servers, coalesce(sum(players), 0) AS players, count(DISTINCT cidr) AS blocks
        FROM rb
        WHERE coalesce(org_name, netname) IS NOT NULL
          AND lower(coalesce(org_name, netname)) <> lower(coalesce(as_name, ''))
        GROUP BY 1 ORDER BY 6 DESC, 5 DESC LIMIT 30
    """)
    # Game-port spacing per IP (hosts hand out ports in fixed steps), grouped by provider.
    h["port_steps"] = _rows(cur, """
        WITH p AS (
            SELECT s.ip, s.game_port - lag(s.game_port) OVER (PARTITION BY s.ip ORDER BY s.game_port) AS step
            FROM servers s
            WHERE s.excluded IS NULL AND s.last_seen > now() - interval '24 hours' AND s.game_port IS NOT NULL
        ),
        ipstep AS (
            SELECT ip, mode() WITHIN GROUP (ORDER BY step) AS step, count(*) + 1 AS servers
            FROM p WHERE step > 0 GROUP BY ip HAVING count(*) >= 2
        )
        SELECT coalesce(i.provider, i.as_name, '?') AS provider, x.step, count(*) AS ips, sum(x.servers) AS servers
        FROM ipstep x LEFT JOIN ip_info i ON i.ip = x.ip
        GROUP BY 1, 2 ORDER BY 4 DESC LIMIT 25
    """)
    h["fake_networks"] = _rows(cur, """
        SELECT 'AS' || asn AS asn, as_name, servers, active_servers, players_peak_sum, first_flagged
        FROM fake_networks WHERE flagged ORDER BY servers DESC LIMIT 25
    """)
    h["fake_network_totals"] = _rows(cur, """
        SELECT count(*) AS networks, coalesce(sum(servers), 0) AS servers,
               (SELECT count(*) FROM servers WHERE excluded = 'fake_network') AS servers_hidden
        FROM fake_networks WHERE flagged
    """)[0]
    h["empty_ip_farms"] = _rows(cur, """
        SELECT host(s.ip) AS ip, coalesce(i.provider, i.as_name, '?') AS network, count(*) AS servers,
               min(s.current_name) AS example
        FROM servers s LEFT JOIN ip_info i ON i.ip = s.ip
        WHERE s.excluded = 'empty_ip_farm' AND s.last_seen > now() - interval '24 hours'
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30
    """)
    h["farm_networks"] = _rows(cur, """
        SELECT coalesce(i.provider, i.as_name, 'not looked up') AS network, count(*) AS farm_ips,
               sum(f.listings) AS listings
        FROM farms f LEFT JOIN ip_info i ON i.ip = f.ip
        WHERE f.last_seen > now() - interval '24 hours'
        GROUP BY 1 ORDER BY 3 DESC LIMIT 15
    """)
    return h


def _diagnostics(cur) -> dict:
    """Examples behind the trust flags, for checking the rules against real servers."""
    d = {}
    d["versions_answering"] = _rows(cur, """
        SELECT version, count(*) AS servers FROM servers
        WHERE excluded IS NULL AND last_answered > now() - interval '24 hours'
        GROUP BY 1 ORDER BY 2 DESC LIMIT 12
    """)
    d["outdated_flagged_versions"] = _rows(cur, """
        SELECT version, count(*) AS servers FROM servers, jsonb_array_elements(trust_reasons) r
        WHERE excluded IS NULL AND r->>'code' = 'outdated_version'
          AND last_seen > now() - interval '24 hours'
        GROUP BY 1 ORDER BY 2 DESC LIMIT 12
    """)
    d["inflation_top"] = _rows(cur, """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks)
        SELECT host(s.ip) AS ip, s.game_port, left(s.current_name, 60) AS name,
               c.a2s_players AS server_says, c.steam_players AS steam_lists, c.max_players
        FROM player_checks c JOIN servers s ON s.id = c.server_id
        WHERE c.checked_at = (SELECT t FROM t) AND s.excluded IS NULL AND c.online
        ORDER BY c.a2s_players - coalesce(c.steam_players, 0) DESC LIMIT 12
    """)
    d["inflation_gap_buckets"] = _rows(cur, """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks)
        SELECT CASE WHEN a2s_players - steam_players <= 0 THEN 'server <= steam'
                    WHEN a2s_players - steam_players <= 5 THEN '1-5 more'
                    WHEN a2s_players - steam_players <= 20 THEN '6-20 more'
                    WHEN a2s_players - steam_players <= 50 THEN '21-50 more'
                    ELSE '51+ more' END AS gap,
               count(*) AS servers, sum(a2s_players) AS server_players, sum(steam_players) AS steam_players
        FROM player_checks c JOIN servers s ON s.id = c.server_id
        WHERE c.checked_at = (SELECT t FROM t) AND c.online AND s.excluded IS NULL
          AND c.a2s_players IS NOT NULL AND c.steam_players IS NOT NULL
        GROUP BY 1 ORDER BY 1
    """)
    d["player_list_examples"] = _rows(cur, """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks WHERE list_verdict IS NOT NULL)
        (SELECT c.list_verdict AS verdict, host(s.ip) AS ip, s.game_port, left(s.current_name, 50) AS name,
                c.a2s_players AS claims, c.steam_players AS steam_lists, c.list_count, c.list_named,
                c.list_zero_time, c.list_same_time
         FROM player_checks c JOIN servers s ON s.id = c.server_id
         WHERE c.checked_at = (SELECT t FROM t) AND c.list_verdict = 'confirmed'
         ORDER BY c.a2s_players DESC LIMIT 8)
        UNION ALL
        (SELECT c.list_verdict, host(s.ip), s.game_port, left(s.current_name, 50),
                c.a2s_players, c.steam_players, c.list_count, c.list_named, c.list_zero_time, c.list_same_time
         FROM player_checks c JOIN servers s ON s.id = c.server_id
         WHERE c.checked_at = (SELECT t FROM t) AND c.list_verdict = 'fake'
         ORDER BY md5(s.id::text) LIMIT 8)
    """)
    # Do honest servers (own count matches Steam's) return full player lists? Calibrates
    # whether an empty list really means a faked count. Uses the latest full scan, which asks all.
    d["player_list_honest_servers"] = _rows(cur, """
        WITH f AS (SELECT started_at, finished_at FROM scan_runs
                   WHERE kind = 'full' AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1),
        c AS (SELECT c.* FROM player_checks c, f
              WHERE c.checked_at BETWEEN f.started_at - interval '1 minute' AND f.finished_at
                AND c.online AND c.steam_players >= 5
                AND c.a2s_players BETWEEN c.steam_players - 2 AND c.steam_players + 2)
        SELECT count(*) AS honest_servers,
               count(list_count) AS lists_received,
               count(*) FILTER (WHERE list_count = 0) AS empty_lists,
               count(*) FILTER (WHERE list_count >= 0.7 * a2s_players) AS lists_matching_count,
               round(avg(list_count::numeric / nullif(a2s_players, 0)), 2) AS avg_entries_share,
               round(avg(list_named::numeric / nullif(a2s_players, 0)), 2) AS avg_named_share
        FROM c
    """)[0]
    d["player_list_suspects_full_scan"] = _rows(cur, """
        WITH f AS (SELECT started_at, finished_at FROM scan_runs
                   WHERE kind = 'full' AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1)
        SELECT count(*) AS suspects, count(list_count) AS lists_received,
               count(*) FILTER (WHERE list_count = 0) AS empty_lists,
               count(*) FILTER (WHERE list_verdict = 'confirmed') AS confirmed
        FROM player_checks c, f
        WHERE c.checked_at BETWEEN f.started_at - interval '1 minute' AND f.finished_at
          AND c.online AND c.a2s_players > coalesce(c.steam_players, 0) + 5
    """)[0]
    d["duplicate_group_sizes"] = _rows(cur, """
        SELECT CASE WHEN n = 1 THEN '2' WHEN n <= 4 THEN '3-5' WHEN n <= 19 THEN '6-20' ELSE '21+' END
                   AS listings_in_group, count(*) AS groups, sum(n) AS duplicates
        FROM (SELECT main_server_id, count(*) AS n FROM server_links GROUP BY 1) g
        GROUP BY 1 ORDER BY 1
    """)
    d["duplicate_groups_top"] = _rows(cur, """
        SELECT host(m.ip) AS ip, left(m.current_name, 60) AS main_name, count(*) AS duplicates,
               min(l.method) AS method,
               (array_agg(left(s.current_name, 60)))[1] AS a_duplicate_name,
               (array_agg(s.query_port ORDER BY s.query_port))[1:4] AS dup_ports,
               max(sn.players_peak) AS dup_peak_players
        FROM server_links l
        JOIN servers m ON m.id = l.main_server_id
        JOIN servers s ON s.id = l.server_id
        LEFT JOIN server_snapshots sn ON sn.server_id = s.id AND sn.date = current_date
        GROUP BY m.id ORDER BY 3 DESC LIMIT 12
    """)
    d["duplicate_pairs_sample"] = _rows(cur, """
        SELECT host(m.ip) AS ip, m.query_port AS main_port, s.query_port AS dup_port,
               left(m.current_name, 50) AS main_name, left(s.current_name, 50) AS dup_name,
               ms.players_peak AS main_peak, ds.players_peak AS dup_peak, l.method
        FROM server_links l
        JOIN servers m ON m.id = l.main_server_id JOIN servers s ON s.id = l.server_id
        LEFT JOIN server_snapshots ms ON ms.server_id = m.id AND ms.date = current_date
        LEFT JOIN server_snapshots ds ON ds.server_id = s.id AND ds.date = current_date
        WHERE l.method = 'fingerprint_same_ip'
        ORDER BY md5(l.server_id::text) LIMIT 15
    """)
    return d


def _history(cur) -> dict:
    """Restarts, reply times, name details, mod history and permanent totals."""
    h = {}
    live = "s.last_seen > now() - interval '24 hours' AND s.excluded IS NULL"
    h["restarts"] = _rows(cur, """
        SELECT kind, count(*) AS restarts, count(DISTINCT server_id) AS servers,
               min(restarted_at) AS first, max(restarted_at) AS last
        FROM server_restarts GROUP BY kind
    """)
    h["restart_schedules"] = _rows(cur, f"""
        SELECT restart_every_min AS every_min, count(*) AS servers, round(avg(restart_share)::numeric, 2) AS fit
        FROM servers s WHERE restart_every_min IS NOT NULL AND {live} GROUP BY 1 ORDER BY 2 DESC
    """)
    h["restart_examples"] = _rows(cur, f"""
        SELECT s.current_name AS name, s.restart_every_min AS every_min,
               lpad((s.restart_at_min / 60)::text, 2, '0') || ':' || lpad(mod(s.restart_at_min, 60)::text, 2, '0') AS first_utc,
               s.restart_events AS events, s.restart_share AS fit
        FROM servers s WHERE s.restart_every_min IS NOT NULL AND {live}
        ORDER BY s.restart_events DESC LIMIT 8
    """)
    h["recent_restart_samples"] = _rows(cur, """
        SELECT s.current_name AS name, r.restarted_at, r.detected_at, c.list_count, c.list_longest,
               c.list_first_group
        FROM server_restarts r JOIN servers s ON s.id = r.server_id
        JOIN player_checks c ON c.server_id = r.server_id AND c.checked_at = r.detected_at
        WHERE r.kind = 'sessions' ORDER BY r.detected_at DESC, c.list_count DESC LIMIT 6
    """)
    h["sessions_latest_check"] = _rows(cur, """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks WHERE list_longest IS NOT NULL)
        SELECT (SELECT t FROM t) AS checked_at, count(*) AS lists,
               count(*) FILTER (WHERE list_longest > 0) AS with_durations,
               round(avg(list_longest) / 60) AS avg_longest_min,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY list_longest) / 60 AS median_longest_min,
               max(list_longest) / 3600 AS max_longest_h
        FROM player_checks WHERE checked_at = (SELECT t FROM t) AND list_count >= 3
          AND list_verdict IS DISTINCT FROM 'fake'
    """)[0]
    h["reply_times"] = _rows(cur, """
        WITH t AS (SELECT max(checked_at) AS t FROM player_checks WHERE rtt_ms IS NOT NULL)
        SELECT coalesce(i.country, '??') AS country, count(*) AS servers,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY c.rtt_ms) AS median_ms,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY c.rtt_ms) AS p90_ms
        FROM player_checks c JOIN servers s ON s.id = c.server_id LEFT JOIN ip_info i ON i.ip = s.ip
        WHERE c.checked_at = (SELECT t FROM t) AND c.rtt_ms IS NOT NULL AND s.excluded IS NULL
        GROUP BY 1 ORDER BY 2 DESC LIMIT 10
    """)
    h["names"] = _rows(cur, f"""
        SELECT count(*) FILTER (WHERE discord IS NOT NULL)             AS with_discord,
               count(DISTINCT discord)                                 AS distinct_invites,
               count(*) FILTER (WHERE wipe_date IS NOT NULL)           AS with_wipe_date,
               count(*) FILTER (WHERE wipe_date > current_date)        AS wipe_date_ahead,
               count(*) FILTER (WHERE wipe_date >= current_date - 7 AND wipe_date <= current_date) AS wiped_last_7d,
               count(*) FILTER (WHERE fresh_wipe_since IS NOT NULL)    AS fresh_wipe_claims,
               count(*)                                                AS servers
        FROM servers s WHERE {live}
    """)[0]
    h["shared_invites"] = _rows(cur, f"""
        SELECT discord, count(*) AS servers, (array_agg(current_name ORDER BY id))[1:2] AS names
        FROM servers s WHERE discord IS NOT NULL AND {live}
        GROUP BY 1 HAVING count(*) > 1 ORDER BY 2 DESC LIMIT 10
    """)
    h["wipe_examples"] = _rows(cur, f"""
        SELECT current_name AS name, wipe_date, fresh_wipe_since
        FROM servers s WHERE (wipe_date IS NOT NULL OR fresh_wipe_since IS NOT NULL) AND {live}
        ORDER BY last_seen DESC, id LIMIT 8
    """)
    h["mod_history"] = _rows(cur, """
        SELECT (SELECT count(*) FROM mod_daily) AS mod_day_rows,
               (SELECT count(DISTINCT date) FROM mod_daily) AS days,
               (SELECT count(*) FROM mod_updates) AS updates,
               (SELECT count(*) FROM mod_updates WHERE updated_at > now() - interval '7 days') AS updated_last_7d
    """)[0]
    h["check_totals"] = _rows(cur, """
        SELECT count(DISTINCT checked_at) AS checks, count(*) AS rows,
               min(checked_at) AS first, max(checked_at) AS last
        FROM check_totals
    """)[0]
    h["imports"] = _rows(cur, """
        SELECT (SELECT count(*) FROM servers WHERE bm_id IS NOT NULL)             AS bm_matched,
               (SELECT count(*) FROM servers WHERE bm_backfilled_at IS NOT NULL)  AS bm_imported,
               (SELECT count(*) FROM servers WHERE bm_first_seen < now() - interval '1 year') AS bm_seen_over_1y,
               (SELECT count(*) FROM servers WHERE bm_first_seen < now() - interval '30 days') AS bm_seen_over_30d,
               (SELECT min(at) FROM bm_history WHERE metric = 'players')          AS bm_oldest_point,
               (SELECT count(*) FROM mods WHERE changelog_fetched_at IS NOT NULL) AS changelog_mods,
               (SELECT count(*) FROM mod_updates WHERE source = 'changelog')      AS changelog_dates,
               (SELECT min(updated_at) FROM mod_updates)                          AS oldest_mod_update
    """)[0]
    h["bm_series"] = _rows(cur, """
        SELECT metric, resolution, count(DISTINCT server_id) AS servers, count(*) AS points,
               min(at) AS first, max(at) AS last, round(avg(value)::numeric, 1) AS avg_value,
               max(value) AS max_value
        FROM bm_history GROUP BY 1, 2 ORDER BY 1, 2
    """)
    h["bm_examples"] = _rows(cur, """
        SELECT s.current_name AS name, s.bm_id, s.bm_rank, s.bm_first_seen,
               (SELECT round(avg(value)::numeric, 1) FROM bm_history b WHERE b.server_id = s.id
                  AND metric = 'players' AND resolution = 1440) AS bm_daily_avg,
               (SELECT max(players_peak) FROM server_snapshots sn WHERE sn.server_id = s.id
                  AND sn.date >= current_date - 1) AS our_peak
        FROM servers s WHERE s.bm_backfilled_at IS NOT NULL
        ORDER BY s.bm_rank NULLS LAST LIMIT 6
    """)
    h["steam_total_by_check"] = _rows(cur, """
        SELECT started_at, kind, steam_total_players FROM scan_runs
        WHERE steam_total_players IS NOT NULL ORDER BY id DESC LIMIT 6
    """)
    h["by_check"] = _rows(cur, """
        SELECT checked_at, sum(players) AS players, sum(players) FILTER (WHERE kind = 'official') AS official,
               sum(servers) AS servers, sum(with_players) AS with_players
        FROM check_totals WHERE dim = 'all' GROUP BY 1 ORDER BY 1 DESC LIMIT 14
    """)
    return h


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
                       coalesce(sum(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                                         ELSE LEAST(coalesce(a2s_players, steam_players),
                                                    coalesce(steam_players, a2s_players)) END), 0) AS players,
                       count(*) FILTER (WHERE online AND a2s_players IS NOT NULL
                                        AND steam_players > a2s_players + 10) AS steam_higher_by_10,
                       count(*) FILTER (WHERE online AND a2s_players > steam_players + 10) AS server_higher_by_10,
                       count(*) FILTER (WHERE online AND a2s_players > 0
                                        AND a2s_players >= max_players)   AS server_says_full,
                       count(*) FILTER (WHERE list_verdict = 'confirmed')   AS list_confirmed,
                       count(*) FILTER (WHERE list_verdict = 'fake')        AS list_fake,
                       count(*) FILTER (WHERE list_count IS NOT NULL)       AS lists_received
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
                SELECT m.workshop_id, coalesce(m.title, m.name_on_servers) AS title,
                       count(*) AS servers, m.subscribers, m.file_size
                FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists WHERE mod_ids <> '{}')) sm
                JOIN mods m ON m.workshop_id = sm.mod_id
                WHERE sm.server_id NOT IN (SELECT id FROM servers WHERE excluded IS NOT NULL)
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
            diag = _diagnostics(cur)
            hosts = _hosting(cur)
            hist = _history(cur)
            store = storage(cur)
    finally:
        conn.close()

    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc),
        "totals": totals, "latest_check": latest, "runs": runs, "days": days,
        "top_mods": top_mods, "maps": maps, "perspective": persp, "kinds": kinds, "trust": trust,
        "farms": farm_totals, "hosting": hosts, "diagnostics": diag, "real_server_name_scripts": names,
        "history": hist, "storage": store,
        "game": config.GAME,
    }
    return json.loads(json.dumps(data, default=_jsonable))


def storage(cur) -> dict:
    """Database size (whole database and this game's schema, biggest tables) and the newest
    backups, if the backup folder is mounted (BACKUP_DIR, read-only)."""
    import os
    out = {"database_mb": _rows(cur, "SELECT round(pg_database_size(current_database()) / 1048576.0) AS mb")[0]["mb"]}
    out["schemas_mb"] = _rows(cur, """
        SELECT n.nspname AS schema, round(sum(pg_total_relation_size(c.oid)) / 1048576.0) AS mb
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r' AND n.nspname IN ('public', 'rust', 'sdtd', 'scum', 'pz', 'asa')
        GROUP BY 1 ORDER BY 2 DESC""")
    out["biggest_tables_mb"] = _rows(cur, """
        SELECT c.relname AS "table", round(pg_total_relation_size(c.oid) / 1048576.0) AS mb,
               c.reltuples::bigint AS rows_estimate
        FROM pg_class c WHERE c.relkind = 'r' AND c.relnamespace = to_regnamespace(current_schema())
        ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 6""")
    d = config.BACKUP_DIR
    if d and os.path.isdir(d):
        files = sorted((f for f in os.listdir(d) if f.startswith("launcherdb-") and f.endswith(".sql.gz")),
                       reverse=True)
        info = []
        for f in files[:3]:
            st = os.stat(os.path.join(d, f))
            info.append({"file": f, "mb": round(st.st_size / 1048576, 1),
                         "written": dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat(timespec="minutes")})
        b = {"count": len(files), "total_mb": round(sum(os.path.getsize(os.path.join(d, f)) for f in files) / 1048576),
             "newest": info}
        for name in ("last-backup.txt", "offsite-last.txt"):
            p = os.path.join(d, name)
            if os.path.exists(p):
                b[name.split(".")[0].replace("-", "_")] = open(p, encoding="utf-8", errors="replace").read().strip()[:300]
        out["backups"] = b
    return out


def last_24h(cur, now: dt.datetime | None = None) -> dict:
    """Every run of the last 24 hours in a few numbers, so the latest summary line alone shows how
    the whole day went (the log reader only keeps about 300 lines; DayZ fills that in 2 hours)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    runs = _rows(cur, """
        SELECT id, kind, started_at, finished_at, servers_listed, servers_answered, error
        FROM scan_runs WHERE started_at > %s - interval '24 hours' ORDER BY started_at""", (now,))
    out: dict = {"since": (now - dt.timedelta(hours=24)).isoformat(timespec="minutes")}
    for kind in sorted({r["kind"] for r in runs}):
        rs = [r for r in runs if r["kind"] == kind]
        done = [r for r in rs if r["finished_at"] and not r["error"]]
        k = {"ok": len(done), "failed": sum(1 for r in rs if r["error"]),
             "unfinished": sum(1 for r in rs if not r["finished_at"] and not r["error"]
                               and r["started_at"] < now - dt.timedelta(hours=2))}
        listed = [r["servers_listed"] for r in done if r["servers_listed"] is not None]
        answered = [r["servers_answered"] for r in done if r["servers_answered"] is not None]
        if kind != "imports" and listed:
            k["listed"] = [min(listed), max(listed)]
        if answered:
            k["answered"] = [min(answered), max(answered)]
        if kind == "light" and len(rs) > 1:
            starts = [r["started_at"] for r in rs]
            k["longest_gap_h"] = round(max((b - a).total_seconds() for a, b in zip(starts, starts[1:])) / 3600, 1)
        if kind == "light":
            k["last_started"] = rs[-1]["started_at"].isoformat(timespec="minutes")
        out[kind] = k
    out["failures"] = [{"id": r["id"], "kind": r["kind"], "at": r["started_at"].isoformat(timespec="minutes"),
                        "error": (r["error"] or "")[:160]} for r in runs if r["error"]][-5:]
    out["hidden"] = {r["excluded"]: r["n"] for r in _rows(cur, """
        SELECT excluded, count(*) AS n FROM servers
        WHERE excluded IS NOT NULL AND last_seen > %s - interval '24 hours' GROUP BY 1""", (now,))}
    return out


def list_health(cur, now: dt.datetime | None = None) -> dict:
    """How complete Steam's server list looked in each check of the last 24 hours: servers kept,
    farm listings, and checks refused as incomplete (list_guard.py). A farm wave pushes Steam's
    replies to their cap; this is where a list that came back short shows up."""
    now = now or dt.datetime.now(dt.timezone.utc)
    runs = _rows(cur, """
        SELECT kind, started_at, servers_listed, farm_listings, steam_listings, error
        FROM scan_runs WHERE kind IN ('light', 'full') AND finished_at IS NOT NULL
          AND started_at > %s - interval '24 hours' ORDER BY started_at""", (now,))
    ok = [r for r in runs if not r["error"] and r["servers_listed"] is not None]
    out = {"refused": sum(1 for r in runs if (r["error"] or "").startswith(("list incomplete", "list stale")))}
    for key in ("servers_listed", "farm_listings", "steam_listings"):
        vals = [r[key] for r in ok if r[key] is not None]
        if vals:
            out[key] = [min(vals), max(vals)]
    out["recent"] = [[r["started_at"].strftime("%H:%M"), r["kind"][0], r["servers_listed"],
                      r["farm_listings"], "refused" if r["error"] else "ok"] for r in runs][-6:]
    return out


def summary() -> dict:
    """The short version: totals, the latest check, the latest runs and storage."""
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            s = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "game": config.GAME}
            s["totals"] = _rows(cur, """
                SELECT count(*) AS servers_known,
                       count(*) FILTER (WHERE last_seen > now() - interval '24 hours') AS listed_24h,
                       count(*) FILTER (WHERE last_answered > now() - interval '24 hours') AS answered_24h
                FROM servers WHERE excluded IS NULL""")[0]
            s["latest_check"] = _rows(cur, """
                WITH last AS (SELECT max(checked_at) AS t FROM player_checks)
                SELECT (SELECT t FROM last) AS checked_at, count(*) AS servers,
                       count(*) FILTER (WHERE online) AS online,
                       coalesce(sum(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                                         ELSE LEAST(coalesce(a2s_players, steam_players),
                                                    coalesce(steam_players, a2s_players)) END), 0) AS players
                FROM player_checks WHERE checked_at = (SELECT t FROM last)""")[0]
            s["runs"] = _rows(cur, """
                SELECT id, kind, started_at, finished_at, servers_listed, servers_answered, error
                FROM scan_runs ORDER BY id DESC LIMIT 3""")
            s["last_24h"] = last_24h(cur)
            try:
                s["list_health"] = list_health(cur)
            except Exception:  # noqa: BLE001
                conn.rollback()
                log.exception("List health failed")
            try:   # servers whose own player count looks inflated (suspect_counts.py), measured only
                from . import suspect_counts
                s["suspect_counts"] = suspect_counts.compact(cur)
            except Exception:  # noqa: BLE001
                conn.rollback()
                log.exception("Suspect counts failed")
            s["storage"] = storage(cur)
        return s
    finally:
        conn.close()


def log_status(full: bool = False) -> None:
    """full: the whole report (once a day, after the full scan; ~50-130 KB). Otherwise a short
    summary, so the log reader's window (about 300 lines) keeps the check lines."""
    try:
        if full:
            marker = MARKER if config.IS_DAYZ else f"LAUNCHERDB_STATUS_{config.GAME.upper()} "
            log.info(marker + json.dumps(collect(), separators=(",", ":")))
        else:
            log.info(f"LAUNCHERDB_SUMMARY_{config.GAME.upper()} "
                     + json.dumps(summary(), separators=(",", ":"), default=_jsonable))
    except Exception:  # noqa: BLE001 - status must never break scanning
        log.exception("Could not build status summary")


def backup_state(folder: str | None = None) -> dict | None:
    """Whether the last database backup and its off-site copy worked, from the notes the backup service leaves."""
    d = folder or config.BACKUP_DIR

    def read(name: str) -> str:
        try:
            return open(os.path.join(d, name), encoding="utf-8", errors="replace").read().strip()
        except OSError:
            return ""
    last, off = read("last-backup.txt"), read("offsite-last.txt")
    if not last:
        return None
    return {"at": last.split(" ")[0], "ok": last.split(" ")[1:2] == ["ok"], "offsite_ok": off.split(" ")[1:2] == ["ok"] if off else None}


def note_backups(conn) -> None:
    """For /v1/health: the API can't see the backup folder, DayZ's scanner can."""
    try:
        b = backup_state()
        if b:
            db.meta_set(conn, "backup_status", json.dumps(b))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Backup state failed")
