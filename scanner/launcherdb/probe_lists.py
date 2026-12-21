"""One-off look at DayZ servers whose own player counts are far above Steam's (Dec 2026).

On 21 Dec 2026 two addresses (195.208.126.193, 195.208.127.100) had 25 servers each, all
claiming 100-127 of 127 players while Steam showed far fewer, and their player lists were good
enough for playerlist.verdict() to call them 'confirmed'. This queries every server on the
suspect addresses, BLACKLINE (already marked as inflated) and some busy unsuspected servers as
a control, twice, PROBE_GAP seconds apart, and compares the player lists. Real players:

- can't be on two servers at the same moment (names shared between servers, same round);
- stay connected between rounds, and their connected time grows by about the gap;
- turn over a little in 90 seconds, not wholesale.

Only counts are logged (LAUNCHERDB_PROBE_PLAYERLISTS); no player names are stored or logged.
Run once by the DayZ scanner after start-up (meta 'probe_playerlists_done').
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from collections import Counter

from . import a2s, db

log = logging.getLogger(__name__)

META_KEY = "probe_playerlists_done"
SUSPECT_IPS = ["195.208.126.193", "195.208.127.100", "94.247.213.212"]
MARKED_IPS = ["185.125.216.184"]   # BLACKLINE: marked inflated on 18 Dec
CONTROL = 12                       # busiest servers with no suspect sign and Steam agreeing
PROBE_GAP = 90                     # seconds between the two rounds


def _servers(cur) -> dict[str, list[tuple[int, str, int, int | None]]]:
    """group -> [(server_id, ip, query_port, steam_players at the latest check)]"""
    out: dict[str, list] = {}
    q = """SELECT s.id, host(s.ip), s.query_port,
                  (SELECT pc.steam_players FROM player_checks pc WHERE pc.server_id = s.id
                   ORDER BY pc.checked_at DESC LIMIT 1)
           FROM servers s WHERE host(s.ip) = %s AND s.last_seen > now() - interval '1 day'"""
    for ip in SUSPECT_IPS + MARKED_IPS:
        cur.execute(q, (ip,))
        out[ip] = cur.fetchall()
    cur.execute("""
        SELECT s.id, host(s.ip), s.query_port, pc.steam_players
        FROM player_checks pc JOIN servers s ON s.id = pc.server_id
        WHERE pc.checked_at = (SELECT max(checked_at) FROM player_checks)
          AND pc.a2s_players >= 60 AND pc.steam_players >= 0.8 * pc.a2s_players
          AND NOT s.inflated_count AND host(s.ip) <> ALL(%s)
        ORDER BY pc.a2s_players DESC LIMIT %s""", (SUSPECT_IPS + MARKED_IPS, CONTROL))
    out["control"] = cur.fetchall()
    return out


async def _round(servers) -> dict[int, tuple[int | None, list]]:
    async def one(sid, ip, port):
        try:
            info = await a2s.query_info(ip, port)
            players = await a2s.query_players(ip, port)
            return sid, (info.players, players)
        except Exception:  # noqa: BLE001
            return sid, (None, [])
    return dict(await asyncio.gather(*(one(sid, ip, port) for sid, ip, port, _ in servers)))


def compare(servers, r1: dict, r2: dict, gap: float) -> dict:
    steam = {sid: st for sid, _, _, st in servers}
    claimed = [r1[s][0] for s in r1 if r1[s][0] is not None]
    answered = [s for s in r1 if r1[s][0] is not None]
    # names on more than one server of the group in the same round
    shared = []
    for rnd in (r1, r2):
        seen = Counter()
        for sid, (_, pl) in rnd.items():
            for n in {p.name.strip() for p in pl if p.name and p.name.strip()}:
                seen[n] += 1
        total = sum(seen.values())
        shared.append(round(sum(c for c in seen.values() if c > 1) / total, 3) if total else None)
    kept, grew_ok, went_back, deltas, entries, named = 0, 0, 0, [], 0, 0
    turnover = []
    for sid in answered:
        a = {p.name.strip(): p.duration for p in r1[sid][1] if p.name and p.name.strip()}
        b = {p.name.strip(): p.duration for p in r2.get(sid, (None, []))[1] if p.name and p.name.strip()}
        entries += len(r1[sid][1])
        named += len(a)
        if a and b:
            both = a.keys() & b.keys()
            turnover.append(1 - len(both) / len(a))
            for n in both:
                d = b[n] - a[n]
                deltas.append(d)
                kept += 1
                if abs(d - gap) <= 20:
                    grew_ok += 1
                if d < 0:
                    went_back += 1
    durations = [p.duration for sid in answered for p in r1[sid][1]]
    return {
        "servers": len(servers), "answered": len(answered),
        "claimed": sum(claimed), "steam": sum(st or 0 for st in steam.values()),
        "list_entries": entries, "named": named,
        "names_shared_across_servers": shared,
        "turnover_in_gap": round(statistics.mean(turnover), 3) if turnover else None,
        "kept_names": kept,
        "time_grew_by_gap": round(grew_ok / kept, 3) if kept else None,
        "time_went_back": round(went_back / kept, 3) if kept else None,
        "median_time_change_s": round(statistics.median(deltas), 1) if deltas else None,
        "median_connected_min": round(statistics.median(durations) / 60, 1) if durations else None,
        "connected_under_1min": round(sum(1 for d in durations if d < 60) / len(durations), 3) if durations else None,
        "names_with_digits": round(sum(1 for sid in answered for p in r1[sid][1]
                                       if any(ch.isdigit() for ch in p.name)) / entries, 3) if entries else None,
    }


async def run(conn) -> dict:
    with conn.cursor() as cur:
        groups = _servers(cur)
    conn.commit()
    everything = [s for g in groups.values() for s in g]
    t0 = time.monotonic()
    r1 = await _round(everything)
    await asyncio.sleep(max(0.0, PROBE_GAP - (time.monotonic() - t0)))
    gap = time.monotonic() - t0
    r2 = await _round(everything)
    rep = {"gap_s": round(gap), "groups": {}}
    for name, servers in groups.items():
        ids = {s[0] for s in servers}
        rep["groups"][name] = compare(servers, {k: v for k, v in r1.items() if k in ids},
                                      {k: v for k, v in r2.items() if k in ids}, gap)
    # names on servers of different groups at the same moment (suspects vs control)
    by_group = {}
    for name, servers in groups.items():
        by_group[name] = {p.name.strip() for s in servers for p in r1.get(s[0], (None, []))[1]
                          if p.name and p.name.strip()}
    rep["names_also_on_control"] = {g: len(by_group[g] & by_group["control"]) for g in by_group if g != "control"}
    rep["names_shared_between_suspect_ips"] = len(by_group[SUSPECT_IPS[0]] & by_group[SUSPECT_IPS[1]])
    log.info("LAUNCHERDB_PROBE_PLAYERLISTS %s", json.dumps(rep, separators=(",", ":")))
    db.meta_set(conn, META_KEY, "1")
    conn.commit()
    return rep


def run_once() -> None:
    conn = db.connect()
    try:
        if db.meta_get(conn, META_KEY):
            return
        asyncio.run(run(conn))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Player-list probe failed")
    finally:
        conn.close()
