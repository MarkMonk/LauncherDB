"""Typical connected time per Rust server, to tell bots from people.

The probe of 22 Dec 2026 (probe_lists.py) showed that Rust servers claiming far more players than
Steam return lists whose times do move, but on some of them half the "players" had been connected
for 57+ hours, against about 1.5 hours on servers Steam agrees with. player_checks.list_median
keeps each list's median connected time (one number, no names). After every check this logs
LAUNCHERDB_CONNTIME_RUST: how that figure is spread over the last DAYS days on

- normal servers: Steam shows at least NORMAL_SHARE of the server's own count
- suspect servers: Steam shows under SUSPECT_SHARE of it
- between: the rest

and how many of each lie above some possible cut-offs.

Rule since 25 Dec 2026 (idle()): connected time alone can't tell bots from people (15 normal servers with
4,254 players lie above 24 h), but a server where Steam shows under SUSPECT_SHARE of the players *and* the
typical connected time is over IDLE_H is counted at Steam's figure (suspect_counts.apply). It stays visible
and keeps its trust score: some belong to well-known networks, where these may be people left idle. It is
let go again only when it is clearly past the line (KEEP_SHARE, KEEP_H), so counts don't jump about.
Facepunch's own servers, test servers included, are never marked.

Since 26 Dec 2026 "uptime" in the report, measured only: players connected for longer than their server has
been running (rust_details.over_uptime). That can't be real, however long people like to stay. Per group:
servers compared, servers where at least half of the players are impossible, the players those claim, and
the share of impossible players overall; then the servers themselves, and every marked server with its share.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

log = logging.getLogger(__name__)

DAYS = 3
MIN_ENTRIES = 10      # smaller lists have no meaningful median
MIN_CHECKS = 3
NORMAL_SHARE = 0.8
SUSPECT_SHARE = 0.3
CUTOFFS_H = (3, 6, 12, 24, 48)
IDLE_H, KEEP_H = 24.0, 12.0
KEEP_SHARE = 0.4
IDLE_CHECKS = 6       # checks needed before a server is marked

_SQL = """
SELECT s.id, host(s.ip) || ':' || s.query_port AS address, count(*) AS checks,
       avg(c.a2s_players)::float AS own, avg(coalesce(c.steam_players, 0))::float AS steam,
       (percentile_cont(0.5) WITHIN GROUP (ORDER BY c.list_median) / 3600)::float AS typical_h,
       count(*) FILTER (WHERE c.list_verdict = 'confirmed')::float / count(*) AS confirmed,
       coalesce(s.is_official, false) AS official, s.inflated_why = 'idle' AS marked,
       max(u.checks) AS up_checks, max(u.players) AS up_players, max(u.over) AS up_over, max(u.uptime_h) AS uptime_h
FROM player_checks c JOIN servers s ON s.id = c.server_id
LEFT JOIN LATERAL (
    SELECT sum(p.list_checks) AS checks, sum(p.list_players) AS players, sum(p.list_over) AS over,
           (array_agg(p.uptime_s ORDER BY p.date DESC))[1]::float / 3600 AS uptime_h
    FROM rust_performance p
    WHERE p.server_id = s.id AND p.list_checks > 0 AND p.date > (%(now)s AT TIME ZONE 'UTC')::date - %(days)s) u ON true
WHERE c.checked_at > %(now)s - make_interval(days => %(days)s) AND c.checked_at <= %(now)s
  AND c.online AND c.list_median IS NOT NULL AND c.list_count >= %(min_entries)s
  AND c.a2s_players > 0 AND s.excluded IS NULL
GROUP BY s.id HAVING count(*) >= %(min_checks)s
"""


def _pct(values: list[float], q: float) -> float:
    return round(values[min(len(values) - 1, int(q * len(values)))], 1)


def _rows(cur, now: dt.datetime) -> list[dict]:
    cur.execute(_SQL, {"now": now, "days": DAYS, "min_entries": MIN_ENTRIES, "min_checks": MIN_CHECKS})
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def idle(cur, now: dt.datetime) -> list[dict]:
    """Servers to count at Steam's figure: few of their players on Steam, and connected for days."""
    out = []
    for r in _rows(cur, now):
        share, limit = (KEEP_SHARE, KEEP_H) if r["marked"] else (SUSPECT_SHARE, IDLE_H)
        if not r["official"] and r["steam"] / r["own"] < share and r["typical_h"] > limit and (
                r["marked"] or r["checks"] >= IDLE_CHECKS):
            out.append(r)
    return sorted(out, key=lambda r: -r["own"])


def _over(r: dict) -> float | None:
    """Share of the players on a server's lists connected for longer than it has been up."""
    return float(r["up_over"]) / float(r["up_players"]) if r["up_players"] else None


def _uptime(groups: dict[str, list[dict]]) -> dict:
    out: dict = {"groups": {}}
    for name, rows in groups.items():
        seen = [r for r in rows if _over(r) is not None]
        most = [r for r in seen if _over(r) >= 0.5]
        players = sum(float(r["up_players"]) for r in seen)
        out["groups"][name] = {"compared": len(seen), "mostly_impossible": len(most),
                               "players_on_those": round(sum(r["own"] for r in most)),
                               "impossible_share": round(sum(float(r["up_over"]) for r in seen) / players, 4) if players else None}

    def line(r):       # address, own count, Steam's, typical hours, hours up, impossible share, lists, marked
        return [r["address"], round(r["own"]), round(r["steam"]), round(r["typical_h"], 1),
                None if r["uptime_h"] is None else round(r["uptime_h"], 1),
                None if _over(r) is None else round(_over(r), 2), int(r["up_checks"] or 0), bool(r["marked"])]
    rows = sorted((r for g in groups.values() for r in g), key=lambda r: -r["own"])
    out["servers"] = [line(r) for r in rows if (_over(r) or 0) >= 0.5][:60]
    out["marked"] = [line(r) for r in rows if r["marked"] and (_over(r) or 0) < 0.5][:40]
    return out


def report(cur, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    cur.execute("SELECT min(checked_at), count(DISTINCT checked_at) FROM player_checks "
                "WHERE list_median IS NOT NULL AND checked_at > %s - make_interval(days => %s)", (now, DAYS))
    since, checks = cur.fetchone()
    groups: dict[str, list[dict]] = {"normal": [], "between": [], "suspect": []}
    for r in _rows(cur, now):
        share = r["steam"] / r["own"]
        groups["normal" if share >= NORMAL_SHARE else "suspect" if share < SUSPECT_SHARE else "between"].append(r)
    out: dict = {"since": since.isoformat(timespec="minutes") if since else None, "checks": checks, "groups": {}}
    for name, rows in groups.items():
        hours = sorted(r["typical_h"] for r in rows)
        out["groups"][name] = {
            "servers": len(rows), "own_avg": round(sum(r["own"] for r in rows)),
            "steam_avg": round(sum(r["steam"] for r in rows)),
            "typical_h": {f"p{int(q * 100)}": _pct(hours, q) for q in (0.5, 0.9, 0.95, 0.99)} if hours else None,
            # cut-off -> [servers above it, players they claim]
            "above_h": {str(h): [sum(1 for r in rows if r["typical_h"] > h),
                                 round(sum(r["own"] for r in rows if r["typical_h"] > h))] for h in CUTOFFS_H},
        }
    out["suspects"] = [[r["address"], round(r["own"]), round(r["steam"]), round(r["typical_h"], 1),
                        round(r["confirmed"], 2)]
                       for r in sorted(groups["suspect"], key=lambda r: -r["own"])[:40]]
    out["uptime"] = _uptime(groups)
    return out


def run_and_log(conn, now: dt.datetime | None = None) -> dict:
    with conn.cursor() as cur:
        rep = report(cur, now)
    conn.commit()
    log.info("LAUNCHERDB_CONNTIME_RUST %s", json.dumps(rep, separators=(",", ":")))
    return rep
