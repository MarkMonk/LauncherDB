"""Servers whose own player count looks inflated, and what we do about it.

Found in Dec 2026: 12 Russian servers on one host (185.125.216.184) claim 60-95 players each
while Steam's list shows them empty, and every one reports a login queue exactly equal to its
player count (95 players, 95 queued, 100 slots), which a real server can't have. Their own player
lists match their own counts, so the player-list check (playerlist.py) passes them.

Over the last DAYS days of our checks (online checks only), a server is listed when either:
  - own_over_steam: its own count averages MIN_PLAYERS+ while Steam's averages under
    STEAM_SHARE of it, or Steam shows 0 in STEAM_ZERO_SHARE+ of the checks where it claims
    players, or
  - queue_equals_players: in QUEUE_SHARE+ of its checks with MIN_QUEUE+ players, the reported
    queue is exactly the player count.
Both need MIN_CHECKS checks. The report gives each server's averages and shares, grouped by IP.

Rule (added 18 Dec 2026, after three days of measuring): a server showing BOTH signs is marked
servers.inflated_count. Its checks are stored with list_verdict 'inflated' instead of 'confirmed',
so everything that counts players (feed, stats, busy hours, reports) uses the lower of its own and
Steam's figure, which is Steam's. Its checks of the last BUSY_WINDOW_DAYS are re-marked the same
way when it is flagged. Nothing is hidden. Checked after every analysis: a server that stops
showing both signs is unmarked, and its next checks count normally again. On the day it was added
this matched exactly the 19 servers on 185.125.216.184.

Rust, since 25 Dec 2026: servers whose players are mostly missing from Steam and have been connected for
days (conn_times.idle) are counted at Steam's figure the same way, with inflated_why 'idle' instead of
'queue'. Their last IDLE_WINDOW_DAYS are re-marked, and their trust score isn't touched.

Owners: GET /v1/{game}/admin/suspect-counts. A compact version rides in every status line.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from . import config, conn_times

log = logging.getLogger(__name__)

DAYS = 3
MIN_CHECKS = 6
MIN_PLAYERS = 10
STEAM_SHARE = 0.3
STEAM_ZERO_SHARE = 0.8
QUEUE_SHARE = 0.8
MIN_QUEUE = 5
IDLE_WINDOW_DAYS = 3     # as far back as connected times are looked at
BUSY_WINDOW_DAYS = 14   # busy.py's window: re-mark that much history when a server is flagged

_SQL = """
WITH c AS (
    SELECT server_id,
           count(*)                                                           AS checks,
           avg(a2s_players)::float                                            AS own_avg,
           avg(steam_players)::float                                          AS steam_avg,
           max(a2s_players)                                                   AS own_max,
           count(*) FILTER (WHERE a2s_players > 0)                            AS claimed,
           count(*) FILTER (WHERE a2s_players > 0 AND coalesce(steam_players, 0) = 0) AS steam_zero,
           count(*) FILTER (WHERE a2s_players >= %(min_queue)s)               AS big,
           count(*) FILTER (WHERE a2s_players >= %(min_queue)s AND queue = a2s_players) AS queue_eq,
           count(*) FILTER (WHERE list_verdict = 'confirmed')                 AS list_confirmed,
           avg(list_longest)::float / 60                                      AS list_longest_min
    FROM player_checks
    WHERE checked_at > %(now)s - make_interval(days => %(days)s) AND online
    GROUP BY server_id
    HAVING count(*) >= %(min_checks)s
)
SELECT s.id, host(s.ip) AS ip, s.game_port, left(s.current_name, 60) AS name,
       coalesce(i.provider, i.as_name) AS network, i.country,
       c.checks, round(c.own_avg::numeric, 1) AS own_avg, round(c.steam_avg::numeric, 1) AS steam_avg,
       c.own_max,
       round((c.steam_zero::float / nullif(c.claimed, 0))::numeric, 2) AS steam_zero_share,
       round((c.queue_eq::float / nullif(c.big, 0))::numeric, 2) AS queue_equals_share,
       round((c.list_confirmed::float / c.checks)::numeric, 2) AS list_confirmed_share,
       round(c.list_longest_min::numeric, 0) AS list_longest_min,
       (c.own_avg >= %(min_players)s
        AND (coalesce(c.steam_avg, 0) < %(steam_share)s * c.own_avg
             OR c.steam_zero::float / nullif(c.claimed, 0) >= %(steam_zero_share)s)) AS own_over_steam,
       (c.big >= %(min_checks)s AND c.queue_eq::float / c.big >= %(queue_share)s) AS queue_equals_players
FROM c JOIN servers s ON s.id = c.server_id LEFT JOIN ip_info i ON i.ip = s.ip
WHERE s.excluded IS NULL
"""


def find(cur, now: dt.datetime | None = None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    cur.execute(_SQL, {"now": now, "days": DAYS, "min_checks": MIN_CHECKS, "min_players": MIN_PLAYERS,
                       "steam_share": STEAM_SHARE, "steam_zero_share": STEAM_ZERO_SHARE,
                       "queue_share": QUEUE_SHARE, "min_queue": MIN_QUEUE})
    cols = [d.name for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    out = [r for r in rows if r["own_over_steam"] or r["queue_equals_players"]]
    for r in out:
        for k in ("own_avg", "steam_avg", "steam_zero_share", "queue_equals_share", "list_confirmed_share",
                  "list_longest_min"):
            if r[k] is not None:
                r[k] = float(r[k])
    return sorted(out, key=lambda r: -(r["own_avg"] or 0))


def _by_ip(rows: list[dict]) -> list[dict]:
    ips: dict[str, dict] = {}
    for r in rows:
        g = ips.setdefault(r["ip"], {"ip": r["ip"], "network": r["network"], "country": r["country"],
                                     "servers": 0, "own_avg_total": 0.0, "both_signs": 0, "example": r["name"]})
        g["servers"] += 1
        g["own_avg_total"] = round(g["own_avg_total"] + (r["own_avg"] or 0), 1)
        g["both_signs"] += bool(r["own_over_steam"] and r["queue_equals_players"])
    return sorted(ips.values(), key=lambda g: -g["own_avg_total"])


def report(cur, now: dt.datetime | None = None) -> dict:
    rows = find(cur, now)
    return {
        "days": DAYS, "servers": len(rows),
        "own_over_steam": sum(1 for r in rows if r["own_over_steam"]),
        "queue_equals_players": sum(1 for r in rows if r["queue_equals_players"]),
        "both": sum(1 for r in rows if r["own_over_steam"] and r["queue_equals_players"]),
        "players_claimed_avg": round(sum(r["own_avg"] or 0 for r in rows)),
        "by_ip": _by_ip(rows)[:30],
        "servers_list": rows[:100],
        "note": "servers with both signs are counted at Steam's figure (inflated_count); nothing is hidden",
    }


def compact(cur, now: dt.datetime | None = None) -> dict:
    """For the status line: the counts and the five biggest IPs."""
    r = report(cur, now)
    cur.execute("SELECT count(*) FROM servers WHERE inflated_count")
    return {k: r[k] for k in ("servers", "own_over_steam", "queue_equals_players", "both", "players_claimed_avg")} | {
        "counted_at_steam": cur.fetchone()[0],
        "top_ips": [[g["ip"], g["servers"], g["own_avg_total"], g["both_signs"]] for g in r["by_ip"][:5]]}


def flagged(cur) -> set[int]:
    cur.execute("SELECT id FROM servers WHERE inflated_count")
    return {r[0] for r in cur.fetchall()}


def apply(conn, now: dt.datetime | None = None) -> dict:
    """Mark servers showing both signs (and Rust's idle ones), unmark the rest; re-mark a newly marked
    server's checks."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        why = {}
        idle = conn_times.idle(cur, now) if config.IS_RUST else []
        why.update((r["id"], "idle") for r in idle)
        why.update((r["id"], "queue") for r in find(cur, now) if r["own_over_steam"] and r["queue_equals_players"])
        before = flagged(cur)
        new, gone = sorted(set(why) - before), sorted(before - set(why))
        rechecked = 0
        for reason, days in (("queue", BUSY_WINDOW_DAYS), ("idle", IDLE_WINDOW_DAYS)):
            ids = [i for i in why if why[i] == reason]
            cur.execute("""UPDATE servers SET inflated_count = true, inflated_why = %s
                           WHERE id = ANY(%s) AND (NOT coalesce(inflated_count, false) OR inflated_why IS DISTINCT FROM %s)""",
                        (reason, ids, reason))
            cur.execute("""UPDATE player_checks SET list_verdict = 'inflated'
                           WHERE server_id = ANY(%s) AND list_verdict = 'confirmed'
                             AND checked_at > %s - make_interval(days => %s)""",
                        ([i for i in new if why[i] == reason], now, days))
            rechecked += cur.rowcount
        if gone:
            cur.execute("UPDATE servers SET inflated_count = false, inflated_why = NULL WHERE id = ANY(%s)", (gone,))
    conn.commit()
    out = {"counted_at_steam": len(why), "newly_marked": len(new), "unmarked": len(gone),
           "checks_recounted": rechecked}
    if new or gone:
        log.info("Inflated player counts: %s", out)
    if config.IS_RUST:   # [address, own count, Steam's, typical hours connected]
        log.info("LAUNCHERDB_IDLE_RUST %s", json.dumps(out | {
            "own": round(sum(r["own"] for r in idle)), "steam": round(sum(r["steam"] for r in idle)),
            "servers": [[r["address"], round(r["own"]), round(r["steam"]), round(r["typical_h"], 1)] for r in idle[:60]]},
            separators=(",", ":")))
    return out
