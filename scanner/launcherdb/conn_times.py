"""Typical connected time per Rust server, to tell bots from people. Measured only.

The probe of 22 Dec 2026 (probe_lists.py) showed that Rust servers claiming far more players than
Steam return lists whose times do move, but on some of them half the "players" had been connected
for 57+ hours, against about 1.5 hours on servers Steam agrees with. player_checks.list_median
keeps each list's median connected time (one number, no names). After every check this logs
LAUNCHERDB_CONNTIME_RUST: how that figure is spread over the last DAYS days on

- normal servers: Steam shows at least NORMAL_SHARE of the server's own count
- suspect servers: Steam shows under SUSPECT_SHARE of it
- between: the rest

and how many of each lie above some possible cut-offs. Nothing is marked and no count changes.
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

_SQL = """
SELECT s.id, host(s.ip) || ':' || s.query_port AS address, count(*) AS checks,
       avg(c.a2s_players)::float AS own, avg(coalesce(c.steam_players, 0))::float AS steam,
       (percentile_cont(0.5) WITHIN GROUP (ORDER BY c.list_median) / 3600)::float AS typical_h,
       count(*) FILTER (WHERE c.list_verdict = 'confirmed')::float / count(*) AS confirmed
FROM player_checks c JOIN servers s ON s.id = c.server_id
WHERE c.checked_at > %(now)s - make_interval(days => %(days)s) AND c.checked_at <= %(now)s
  AND c.online AND c.list_median IS NOT NULL AND c.list_count >= %(min_entries)s
  AND c.a2s_players > 0 AND s.excluded IS NULL
GROUP BY s.id HAVING count(*) >= %(min_checks)s
"""


def _pct(values: list[float], q: float) -> float:
    return round(values[min(len(values) - 1, int(q * len(values)))], 1)


def report(cur, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    cur.execute("SELECT min(checked_at), count(DISTINCT checked_at) FROM player_checks "
                "WHERE list_median IS NOT NULL AND checked_at > %s - make_interval(days => %s)", (now, DAYS))
    since, checks = cur.fetchone()
    cur.execute(_SQL, {"now": now, "days": DAYS, "min_entries": MIN_ENTRIES, "min_checks": MIN_CHECKS})
    cols = [d.name for d in cur.description]
    groups: dict[str, list[dict]] = {"normal": [], "between": [], "suspect": []}
    for row in cur.fetchall():
        r = dict(zip(cols, row))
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
    return out


def run_and_log(conn, now: dt.datetime | None = None) -> dict:
    with conn.cursor() as cur:
        rep = report(cur, now)
    conn.commit()
    log.info("LAUNCHERDB_CONNTIME_RUST %s", json.dumps(rep, separators=(",", ":")))
    return rep
