"""How many genuine servers the name filter hides (EXCLUDE_NAME_SCRIPTS). Counted, never shown.

Servers named in Chinese characters stay out of the feed, the stats and the servers table: the
launcher has no Chinese and its players are mostly in the US and Europe. This only counts them.
At each regular check the ones listed with players are asked directly, and one is genuine when:

  - DayZ, Rust, 7 Days to Die, Project Zomboid: it answers with players, and either its player
    list backs the count or Steam shows at least STEAM_SHARE of it. Players = the honest count.
  - ARK: Wildcard's own list says it has players (it isn't open to fake listings).
  - SCUM: the list is all there is, so nothing can confirm a count. Obvious fakes are taken off:
    more players than slots, or MIN_PLAYERS+ on average with one number in half of MIN_CHECKS+
    checks (the flat_counts.py signs). Those checks are remembered in memory, so a restart
    starts them again.

One row per check in hidden_name_counts (totals only) and a LAUNCHERDB_HIDDEN_NAMES log line.
"""
from __future__ import annotations

import json
import logging
from collections import Counter, deque

from . import config, playerlist

log = logging.getLogger(__name__)

STEAM_SHARE = 0.5
MIN_PLAYERS = 20
FLAT_SHARE = 0.5
MIN_CHECKS = 20
KEEP_CHECKS = 336       # SCUM: a week at one check every 30 minutes

_history: dict[str, deque] = {}


def _key(s) -> str:
    return f"{s.ip}:{s.query_port}"


def is_flat(counts) -> bool:
    return (len(counts) >= MIN_CHECKS and sum(counts) / len(counts) >= MIN_PLAYERS
            and Counter(counts).most_common(1)[0][1] >= FLAT_SHARE * len(counts))


def genuine_players(res) -> int:
    """Players on a genuine server, 0 for one that isn't (or is empty)."""
    s = res.listed
    if config.IS_SCUM:
        if s.max_players and s.players > s.max_players:
            return 0
        return 0 if is_flat(_history.get(_key(s), ())) else s.players
    if config.IS_ASA:
        return s.players
    if res.info is None or res.info.players <= 0:
        return 0
    v = res.list_verdict
    if v == "confirmed":
        return res.info.players
    if v is not None or s.players < STEAM_SHARE * res.info.players:
        return 0
    return playerlist.honest_count(res.info.players, s.players, v)


def remember(listed) -> None:
    """SCUM: keep each hidden server's recent counts, and drop servers no longer listed."""
    for s in listed:
        if s.players > 0:
            _history.setdefault(_key(s), deque(maxlen=KEEP_CHECKS)).append(s.players)
    seen = {_key(s) for s in listed}
    for k in [k for k in _history if k not in seen]:
        del _history[k]


async def count(conn, hidden: list, now) -> dict | None:
    """Never fails the check it runs in. `hidden`: the steam.ListedServer entries left out by name."""
    from . import scan
    try:
        if config.IS_SCUM:
            remember(hidden)
        results = [scan.Result(s) for s in hidden if s.players > 0]
        if not config.LIST_ONLY:
            await scan._paced(results, lambda r: scan._query_server(r, want_rules=False, players="occupied"),  # noqa: SLF001
                              config.QUERY_RATE * 2, config.QUERY_CONCURRENCY)
        good = [n for n in map(genuine_players, results) if n > 0]
        rep = {"hidden": len(hidden), "with_players": len(results),
               "listed_players": sum(r.listed.players for r in results),
               "genuine": len(good), "genuine_players": sum(good), "genuine_10plus": sum(n >= 10 for n in good)}
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO hidden_name_counts (checked_at, hidden, with_players, listed_players,
                               genuine, genuine_players, genuine_10plus) VALUES (%s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT DO NOTHING""", (now, *rep.values()))
            cur.execute("""SELECT count(*), round(avg(genuine))::int, round(avg(genuine_players))::int,
                                  max(genuine_players) FROM hidden_name_counts
                           WHERE checked_at > %s - interval '24 hours'""", (now,))
            checks, servers, players, peak = cur.fetchone()
        conn.commit()
        rep["last_24h"] = {"checks": checks, "avg_genuine": servers, "avg_players": players, "peak_players": peak}
        rep["confirmed"] = not config.IS_SCUM
        log.info("LAUNCHERDB_HIDDEN_NAMES %s", json.dumps(rep, separators=(",", ":")))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Hidden-name count failed")
        return None
