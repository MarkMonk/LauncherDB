"""Servers that moved to another address. Measured only: nothing is joined up.

A server is stored by IP and query port, so one that changes host, IP or port starts again as a
new server with no history. This looks for pairs where an old address stopped being listed and a
new one appeared around or after that (new within NEW_DAYS, at most GAP_DAYS later), and scores
what they share:

  50 Steam's server ID         40 the name, if no other server used it at the same time (else 10)
  25 same mods (3+; 15 if at least 80% alike)      15 Discord link      10 world / cluster ID
  10 same /24 network          5 each: map, slots, query port, gone less than a day

A pair needs the Steam ID or the name, and LIKELY points; STRONG or more is a strong match. Each
old address goes with one new address at most. Farms, fake networks and hidden names don't take
part, nor do old servers that never had a player.

Pairs go to server_moves and stay there. If the old address is listed again later the pair was
wrong (old_returned), which is how the rule gets checked before anything uses it.
Logged as LAUNCHERDB_MOVES at start-up and every EVERY_HOURS hours.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from . import analysis, config, db

log = logging.getLogger(__name__)

NEW_DAYS = 14
GAP_DAYS = 14
OVERLAP = dt.timedelta(hours=3)      # Steam can list the old address a little longer
EVERY_HOURS = 6
STRONG, LIKELY = 70, 50
MAX_GROUP = 30                       # more servers than this with one name: a host's default name
MIN_NAME = 6

_SQL = """
SELECT id, host(ip), query_port, steam_id, coalesce(current_name, ''), map, discord, mod_ids, first_seen,
       last_seen, last_populated,
       CASE WHEN %(sdtd)s THEN coalesce(settings->>'LevelName', settings->>'levelname')
            WHEN %(asa)s THEN settings->>'cluster' END,
       (SELECT sn.max_players FROM server_snapshots sn WHERE sn.server_id = s.id ORDER BY sn.date DESC LIMIT 1)
FROM servers s
WHERE game = %(game)s AND excluded IS NULL AND override IS DISTINCT FROM 'fake'
  AND last_seen > %(now)s - make_interval(days => %(days)s)
"""


@dataclass
class Srv:
    id: int
    ip: str
    port: int
    steam_id: str | None
    name: str
    map: str | None
    discord: str | None
    mods: list[int] | None
    first_seen: dt.datetime
    last_seen: dt.datetime
    last_populated: dt.datetime | None
    world: str | None
    slots: int | None
    key: str = field(init=False)

    def __post_init__(self):
        self.key = analysis.normalize_name(self.name)

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.port}"


def _together(a: Srv, b: Srv) -> bool:
    return min(a.last_seen, b.last_seen) - max(a.first_seen, b.first_seen) > OVERLAP


def score(old: Srv, new: Srv, unique: bool) -> tuple[int, dict]:
    why = {}
    if old.steam_id and old.steam_id == new.steam_id:
        why["steam_id"] = 50
    if len(old.key) >= MIN_NAME and old.key == new.key:
        why["name" if unique else "common_name"] = 40 if unique else 10
    a, b = set(old.mods or ()), set(new.mods or ())
    if len(a) >= 3 and len(b) >= 3:
        if a == b:
            why["mods"] = 25
        elif len(a & b) >= 0.8 * len(a | b):
            why["mods_alike"] = 15
    if old.discord and old.discord == new.discord:
        why["discord"] = 15
    if old.world and old.world == new.world:
        why["world"] = 10
    if analysis.network_of(old.ip) == analysis.network_of(new.ip):
        why["network"] = 10
    for k in ("map", "slots", "port"):
        if getattr(old, k) and getattr(old, k) == getattr(new, k):
            why[k] = 5
    if new.first_seen - old.last_seen < dt.timedelta(days=1):
        why["short_gap"] = 5
    return sum(why.values()), why


def find(servers: list[Srv], now: dt.datetime, latest: dt.datetime) -> list[tuple[Srv, Srv, int, dict]]:
    """[(old, new, score, why)], one new address per old one and the other way round."""
    by_steam, by_name = defaultdict(list), defaultdict(list)
    for s in servers:
        if s.steam_id:
            by_steam[s.steam_id].append(s)
        if len(s.key) >= MIN_NAME:
            by_name[s.key].append(s)
    pairs = []
    for new in servers:
        if new.first_seen < now - dt.timedelta(days=NEW_DAYS):
            continue
        group = by_name.get(new.key, [])
        group = group if len(group) <= MAX_GROUP else []
        same_id = by_steam.get(new.steam_id, []) if new.steam_id else []
        for old in {o.id: o for o in group + (same_id if len(same_id) <= MAX_GROUP else [])}.values():
            if (old.id == new.id or old.last_populated is None or old.last_seen >= latest
                    or old.first_seen >= new.first_seen or old.last_seen > new.first_seen + OVERLAP
                    or old.last_seen < new.first_seen - dt.timedelta(days=GAP_DAYS)):
                continue
            unique = not any(_together(o, old) or _together(o, new) for o in group if o.id not in (old.id, new.id))
            n, why = score(old, new, unique)
            if n >= LIKELY and ("steam_id" in why or "name" in why or "common_name" in why):
                pairs.append((old, new, n, why))
    pairs.sort(key=lambda p: (-p[2], abs(p[1].first_seen - p[0].last_seen), p[0].id, p[1].id))
    out, used_old, used_new = [], set(), set()
    for p in pairs:
        if p[0].id not in used_old and p[1].id not in used_new:
            used_old.add(p[0].id)
            used_new.add(p[1].id)
            out.append(p)
    return out


def run(conn, now: dt.datetime | None = None) -> dict | None:
    """Never fails the check it follows."""
    now = now or dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT max(checked_at) FROM player_checks")
            latest = cur.fetchone()[0]
            if latest is None:
                return None
            cur.execute(_SQL, {"game": config.GAME, "now": now, "days": NEW_DAYS + GAP_DAYS,
                               "sdtd": config.IS_SDTD, "asa": config.IS_ASA})
            servers = [Srv(*r) for r in cur.fetchall()]
            pairs = find(servers, now, latest)
            cur.executemany("""
                INSERT INTO server_moves (old_id, new_id, old_last_seen, new_first_seen, score, why, found_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (old_id, new_id) DO UPDATE SET score = EXCLUDED.score, why = EXCLUDED.why""",
                            [(o.id, n.id, o.last_seen, n.first_seen, sc, Jsonb(why), now) for o, n, sc, why in pairs])
            cur.execute("""UPDATE server_moves m SET old_returned = s.last_seen FROM servers s
                           WHERE s.id = m.old_id AND m.old_returned IS NULL
                             AND s.last_seen > m.new_first_seen + %s AND s.last_seen > m.old_last_seen""", (OVERLAP,))
            cur.execute("""SELECT count(*), count(*) FILTER (WHERE score >= %s),
                                  count(old_returned), count(old_returned) FILTER (WHERE score >= %s)
                           FROM server_moves""", (STRONG, STRONG))
            total, strong, back, back_strong = cur.fetchone()
        conn.commit()
        db.meta_set(conn, "moves_at", now.isoformat())
        busy = sorted(pairs, key=lambda p: (-p[2], -(p[1].last_populated or p[1].first_seen).timestamp()))
        rep = {"servers": len(servers), "found_now": len(pairs), "stored": total, "strong": strong,
               "old_returned": back, "old_returned_strong": back_strong,
               "scores": dict(sorted(Counter(p[2] // 10 * 10 for p in pairs).items())),
               "why": dict(Counter(k for p in pairs for k in p[3]).most_common()),
               "seconds": round(time.monotonic() - t0, 1),
               "examples": [[n.name[:60], o.address, n.address, sc, "+".join(why)]
                            for o, n, sc, why in busy[:6] + busy[-6:][max(0, 12 - len(busy)):]]}
        log.info("LAUNCHERDB_MOVES %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Moved-server search failed")
        return None


def due(conn, now: dt.datetime) -> bool:
    at = db.meta_get(conn, "moves_at")
    return at is None or now - dt.datetime.fromisoformat(at) >= dt.timedelta(hours=EVERY_HOURS)
