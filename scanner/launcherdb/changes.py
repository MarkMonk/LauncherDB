"""Change history: what each server changed, and when.

servers and server_current hold only the latest settings, so a change used to overwrite the old
value. After every regular check the watched values of each server that answered are compared with
the last known ones (server_state) and each difference becomes a row in server_changes, kept for
good. Quick checks don't take part.

Watched, all games: name (ignoring clocks and player counts in it), map, version, slots, password.
  DayZ                perspective, battleye, day/night speed, mods
  Rust                browser tags (wipe schedule, team limit, mode, modded, region ...), secure
  7 Days to Die       XP, loot, blood moon, land claims, zombies, world size, day length, killing
                      mode, EAC (every check); description, website, region, language, difficulty,
                      world, crossplay, modded (daily full scan)
  Project Zomboid     tags (pvp, whitelist, modded); description and mods (daily full scan)
  ARK                 tags, platforms, cluster, mods
  SCUM                server class, play style (what the name says is covered by the name)
Not watched: anything that moves by itself (players, queue, in-game day and time, tick rate), and
wipes and restarts, which have tables of their own.

old_value / new_value are JSON. For lists (mods, tags) they hold only the items removed / added.
A value we couldn't read is no change, a field seen for the first time is only remembered, and a
field that has changed NOISY_PER_DAY times in 24 hours is followed without writing more rows.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections import Counter

from psycopg.types.json import Jsonb

from . import analysis, asa, config, pz, sdtd_list

log = logging.getLogger(__name__)

NOISY_PER_DAY = 6
MAX_TEXT = 2000
LISTS = ("mods", "tags")
_SDTD_LIST = ("killingMode", "bloodMoonEvery", "xp", "loot", "dayLength", "worldSize", "landClaims",
              "maxZombies", "eac")
_SDTD_RULES = ("description", "website", "region", "language", "difficulty", "world", "crossplay", "modded")


def watched(res, tags) -> dict:
    """The values to follow for one server that answered; what couldn't be read is left out."""
    info, s, st = res.info, res.listed, res.settings
    out = {"name": info.name, "map": info.map, "version": info.version, "slots": info.max_players or None,
           "password": info.password}
    mods = None
    if config.IS_DAYZ:
        if tags:
            out |= {"perspective": tags.perspective, "battleye": tags.battleye,
                    "day_speed": tags.time_accel, "night_speed": tags.night_accel}
        if res.mods_source == "a2s":   # DZSA's copy can be older than the server's own list
            mods = res.mods
    elif config.IS_RUST:
        if tags:   # "secure" on its own: read since 28 Dec 2026, so its first sight isn't a change of tags
            out |= {"tags": sorted(set(tags.tags) - {"secure"}) or None, "secure": tags.secure}
    elif config.IS_SDTD:
        li = sdtd_list.parse(s.gametype, s.game_port, s.max_players) or {}
        out |= {k: li.get(k) for k in _SDTD_LIST}
        if tags:
            out |= {k: getattr(tags, k) for k in _SDTD_RULES}
    elif config.IS_PZ:
        out["tags"] = sorted(t for t in tags.tags if not t.startswith("b")) if tags and tags.tags else None
        out["description"] = (st or {}).get("description")
        mods = pz.mod_list(st)
    elif config.IS_ASA:
        out["tags"] = sorted(tags.tags) if tags and tags.tags else None
        out |= {k: (st or {}).get(k) for k in ("platforms", "cluster")}
        mods = asa.mod_list(st)
    elif config.IS_SCUM:
        out |= {k: (st or {}).get(k) for k in ("server_class", "playstyle")}
    if mods is not None:
        out["mods"] = sorted({m[0] for m in mods})
    return {k: v[:MAX_TEXT] if isinstance(v, str) else v for k, v in out.items() if v is not None and v != ""}


def diff(old: dict, new: dict) -> list[tuple[str, object, object]]:
    """[(field, old, new)] for fields known on both sides that differ."""
    out = []
    for k, v in new.items():
        if k not in old or old[k] == v:
            continue
        if k in LISTS:
            out.append((k, [x for x in old[k] if x not in set(v)], [x for x in v if x not in set(old[k])]))
        elif k == "name" and analysis.normalize_name(old[k]) == analysis.normalize_name(v) != "":
            continue
        elif k == "map" and str(old[k]).lower() == str(v).lower():
            continue
        else:
            out.append((k, old[k], v))
    return out


def record(conn, results, now: dt.datetime) -> dict | None:
    """After a check's results are stored (each Result has its server id). Never fails the check."""
    from . import scan
    t0 = time.monotonic()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM servers WHERE excluded IS NOT NULL")
            hidden = {r[0] for r in cur.fetchall()}
            cur.execute("SELECT server_id, state FROM server_state")
            known = dict(cur.fetchall())
            cur.execute("""SELECT server_id, field FROM server_changes WHERE changed_at > %s - interval '24 hours'
                           GROUP BY 1, 2 HAVING count(*) >= %s""", (now, NOISY_PER_DAY))
            noisy = set(cur.fetchall())
            states, rows, skipped = [], [], 0
            for r in results:
                if r.info is None or r.server_id is None or r.server_id in hidden:
                    continue
                tags = scan.parse_tags(r.info.keywords or r.listed.gametype, r.info.name, r.settings)
                new = watched(r, tags)
                old = known.get(r.server_id)
                if old is not None:
                    ch = diff(old, new)
                    write = [c for c in ch if (r.server_id, c[0]) not in noisy]
                    skipped += len(ch) - len(write)
                    rows += [(r.server_id, now, f, Jsonb(a), Jsonb(b)) for f, a, b in write]
                    if not ch and not new.keys() - old.keys():
                        continue
                    new = old | new
                states.append((r.server_id, Jsonb(new), now))
            cur.executemany("""INSERT INTO server_state (server_id, state, updated_at) VALUES (%s, %s, %s)
                               ON CONFLICT (server_id) DO UPDATE SET state = EXCLUDED.state,
                                   updated_at = EXCLUDED.updated_at""", states)
            cur.executemany("""INSERT INTO server_changes (server_id, changed_at, field, old_value, new_value)
                               VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""", rows)
            cur.execute("""SELECT pg_total_relation_size('server_changes') / 1024,
                                  pg_total_relation_size('server_state') / 1024""")
            kb, state_kb = cur.fetchone()
        conn.commit()
        rep = {"servers": len({r[0] for r in rows}), "changes": len(rows),
               "fields": dict(Counter(r[2] for r in rows).most_common()), "noisy_skipped": skipped,
               "first_seen": sum(1 for s in states if s[0] not in known),
               "changes_kb": int(kb), "state_kb": int(state_kb), "seconds": round(time.monotonic() - t0, 1)}
        log.info("LAUNCHERDB_CHANGES %s", json.dumps(rep, separators=(",", ":")))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Change history failed")
        return None
