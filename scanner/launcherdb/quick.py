"""Quick checks: fresh player counts for the servers that matter, between the regular checks.

A regular DayZ check takes about 15 minutes (Steam's list is mostly farm listings, and mods are
read), Rust's about 4, so neither can run every 30 minutes. A quick check asks only the servers
in the launcher feed that had players in the last 24 hours, straight from their own addresses:
no Steam list, no mods, no analysis. 7 Days to Die has them too since 24 Dec 2026.

Busy checks (busy=True, every 10 minutes in between) are the same for fewer servers: those showing
players at the last check of any kind. One that has just emptied drops out until the next quick or
regular check, and one that fills from empty is picked up there.

Results go to their own table, quick_checks (honest player count only, kept KEEP_DAYS days), and
update players, queue and last-populated in server_current, so the feed and the public history
charts get them. player_checks, totals, trust, restarts and every report still see regular checks
only: they take one check as "all servers at that moment", which a quick check is not. A server
that doesn't answer is left as it was (one lost reply isn't "offline"); uptime.py notes the miss.

Honest count: Steam's figure is the one from the last regular check, so
  - a server whose player list backs its count is taken at its word;
  - one known to inflate, or whose list doesn't back it, gets the lower of its own and that figure;
  - with no usable list (no reply, or 250+ players, more than a list can carry), its own count is
    used if the last regular check found it honest, else the lower of the two.
"""
from __future__ import annotations

import datetime as dt
import logging
import time

from . import config, db, gamehub, owners, scan, steam, uptime

log = logging.getLogger(__name__)

KEEP_DAYS = 14          # as far back as the history charts' points go
ACTIVE_HOURS = 24
HONEST_SHARE = 0.8

_CANDIDATES = """
SELECT c.server_id, host(c.ip), c.query_port, c.game_port, c.name, coalesce(c.map_raw, c.map, ''), c.max_players,
       p.steam_players, p.a2s_players, p.list_verdict, s.inflated_count
FROM server_current c JOIN servers s ON s.id = c.server_id
LEFT JOIN player_checks p ON p.server_id = c.server_id AND p.checked_at = c.checked_at
WHERE (c.trust_score IS NULL OR c.trust_score >= %s) AND s.last_populated > %s - make_interval(hours => %s)
  AND (NOT %s OR c.players > 0)
ORDER BY c.players DESC NULLS LAST, c.server_id
"""


def count(own: int, steam_then: int | None, own_then: int | None, verdict: str | None,
          verdict_then: str | None) -> int:
    """Players to show, from this quick reply and the last regular check (`_then`)."""
    lower = min(own, steam_then or 0)
    if verdict == "confirmed":
        return own
    if verdict in ("fake", "inflated"):
        return lower
    honest_then = verdict_then == "confirmed" or (
        verdict_then is None and own_then is not None and (steam_then or 0) >= HONEST_SHARE * own_then)
    return own if honest_then else lower


async def check(conn, now: dt.datetime | None = None, busy: bool = False) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    t0 = time.monotonic()
    with conn.cursor() as cur:
        cur.execute(_CANDIDATES, (gamehub.FEED_MIN_TRUST, now, ACTIVE_HOURS, busy))
        rows = cur.fetchall()
    conn.commit()
    items = []
    for sid, ip, qport, gport, name, map_, maxp, steam_then, own_then, verdict_then, inflated in rows:
        res = scan.Result(steam.ListedServer(ip, qport, gport, None, name or "", map_, "", steam_then or 0,
                                             maxp or 0, ""), inflated=bool(inflated))
        items.append((sid, res, steam_then, own_then, verdict_then))
    await scan._paced(items, lambda x: scan._query_server(x[1], want_rules=False, players="occupied"),   # noqa: SLF001
                      config.QUERY_RATE * 2, config.QUERY_CONCURRENCY)
    out = []
    for sid, res, steam_then, own_then, verdict_then in items:
        if res.info is None:
            continue
        n = count(res.info.players, steam_then, own_then, res.list_verdict, verdict_then)
        tags = scan.parse_tags(res.info.keywords, res.info.name) if res.info.keywords else None
        out.append((sid, n, res.info.max_players, tags.queue if tags else None))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO quick_checks (server_id, checked_at, players, max_players)
                           VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""", [(s, now, n, m) for s, n, m, _ in out])
        cur.executemany("""UPDATE server_current SET players = %s, max_players = coalesce(%s, max_players),
                               queue = coalesce(%s, queue), online = true,
                               last_populated = CASE WHEN %s > 0 THEN %s ELSE last_populated END
                           WHERE server_id = %s""", [(n, m, q, n, now, s) for s, n, m, q in out])
        # to the hour is enough here: servers is a wide table and this runs every few minutes
        cur.execute("""UPDATE servers SET last_populated = %s WHERE id = ANY(%s)
                         AND (last_populated IS NULL OR last_populated < %s - interval '1 hour')""",
                    (now, [s for s, n, *_ in out if n > 0], now))
        cur.execute("DELETE FROM quick_checks WHERE checked_at < %s - make_interval(days => %s)", (now, KEEP_DAYS))
        cur.execute("SELECT count(*), pg_total_relation_size('quick_checks') / 1048576 FROM quick_checks")
        stored, mb = cur.fetchone()
    conn.commit()
    owners.seen(conn, [(sid, res.info.name) for sid, res, *_ in items if res.info])
    uptime.after_quick(conn, [(sid, res, own) for sid, res, _st, own, _v in items], now, "busy" if busy else "quick")
    rep = {"kind": "busy" if busy else "quick", "asked": len(items), "answered": len(out), "with_players": sum(1 for _s, n, *_ in out if n > 0),
           "players": sum(n for _s, n, *_ in out), "seconds": round(time.monotonic() - t0),
           "rows_stored": stored, "mb": int(mb)}
    log.info("Quick check: %s", rep)
    return rep


async def run(busy: bool = False) -> None:
    conn = db.connect()
    try:
        await check(conn, busy=busy)
    except Exception:  # noqa: BLE001 - the regular checks carry on either way
        conn.rollback()
        log.exception("Quick check failed")
    finally:
        conn.close()
