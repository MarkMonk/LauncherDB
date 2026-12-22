"""One-off look at servers whose own player counts are far above Steam's.

Queries every suspect server (suspect_counts.find) and some busy servers Steam agrees with as a
control, twice, PROBE_GAP seconds apart, and compares the player lists. Real players:

- can't be on two servers at the same moment (names shared between servers, same round);
- stay connected between rounds, and their connected time grows by about the gap;
- turn over a little in 90 seconds, not wholesale.

History: DayZ, 21 Dec 2026. 195.208.126.193 and 195.208.127.100 claimed 100-127 players on each
server with Steam at 0; connected times were frozen, every name had digits and 36 names were on
both addresses at once. That led to the named-list rule in playerlist.verdict().
Rust, Dec 2026: 62 servers claim about 3,100 players Steam doesn't show. Moving lists there would
point to real people Steam can't see (e.g. servers that let non-Steam clients in), not fakes.

Only counts are logged (LAUNCHERDB_PROBE_PLAYERLISTS); no player names are stored or logged.
Run once by the Rust scanner after start-up (meta 'probe_playerlists_rust2_done').
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from collections import Counter

from . import a2s, db, scan, suspect_counts

log = logging.getLogger(__name__)

META_KEY = "probe_playerlists_rust2_done"
CONTROL = 15                       # busiest servers with no suspect sign and Steam agreeing
CONTROL_MAX = 200                  # A2S lists stop at about 250 entries: keep to servers that fit
PROBE_RATE = 5                     # servers queried per second
PROBE_TRIES = 3
PROBE_GAP = 90                     # seconds between the two rounds
TIME_SLACK = 3                     # seconds a connected time may be off and still match


def _servers(cur) -> dict[str, list[tuple[int, str, int, int | None]]]:
    """group -> [(server_id, ip, query_port, steam_players at the latest check)]. Suspect IPs with
    two or more servers are a group each; the rest are together in 'single'."""
    suspects = [r["id"] for r in suspect_counts.find(cur)]
    cur.execute("""
        SELECT s.id, host(s.ip), s.query_port,
               (SELECT pc.steam_players FROM player_checks pc WHERE pc.server_id = s.id
                ORDER BY pc.checked_at DESC LIMIT 1)
        FROM servers s WHERE s.id = ANY(%s) ORDER BY s.ip, s.query_port""", (suspects,))
    rows = cur.fetchall()
    per_ip = Counter(r[1] for r in rows)
    out: dict[str, list] = {}
    for r in rows:
        out.setdefault(r[1] if per_ip[r[1]] > 1 else "single", []).append(r)
    cur.execute("""
        SELECT s.id, host(s.ip), s.query_port, pc.steam_players
        FROM player_checks pc JOIN servers s ON s.id = pc.server_id
        WHERE pc.checked_at = (SELECT max(checked_at) FROM player_checks)
          AND pc.a2s_players BETWEEN 40 AND %s AND pc.steam_players >= 0.8 * pc.a2s_players
          AND s.excluded IS NULL AND NOT s.inflated_count AND s.id <> ALL(%s)
        ORDER BY pc.a2s_players DESC LIMIT %s""", (CONTROL_MAX, suspects, CONTROL))
    out["control"] = cur.fetchall()
    return out


def times_matching(before: list[float], after: list[float], shift: float) -> int:
    """How many connected times in `before` have a partner in `after`, `shift` seconds later.
    Works without names, which some servers leave blank."""
    a, b = sorted(before), sorted(after)
    i = j = n = 0
    while i < len(a) and j < len(b):
        d = b[j] - (a[i] + shift)
        if abs(d) <= TIME_SLACK:
            n, i, j = n + 1, i + 1, j + 1
        elif d < 0:
            j += 1
        else:
            i += 1
    return n


async def _round(servers) -> dict[int, tuple[int | None, list, float]]:
    """server_id -> (claimed, player list, when the list arrived). Paced and retried: the first
    Rust run (22 Dec 2026) sent everything at once and half the second round got no answer."""
    async def one(i, sid, ip, port):
        await asyncio.sleep(i / PROBE_RATE)
        for _ in range(PROBE_TRIES):
            try:
                info = await a2s.query_info(ip, port)
                scan.uncap_rust_counts(info)
                players = await a2s.query_players(ip, port)
                return sid, (info.players, players, time.monotonic())
            except Exception:  # noqa: BLE001
                await asyncio.sleep(1)
        return sid, (None, [], 0.0)
    return dict(await asyncio.gather(*(one(i, sid, ip, port) for i, (sid, ip, port, _) in enumerate(servers))))


def compare(servers, r1: dict, r2: dict, gap: float) -> dict:
    """gap: seconds between rounds, used where a server's own two reply times aren't known."""
    def gap_of(sid):
        x, y = r1[sid], r2.get(sid, ())
        return y[2] - x[2] if len(x) > 2 and len(y) > 2 and x[2] and y[2] else gap
    steam = {sid: st for sid, _, _, st in servers}
    claimed = [r1[s][0] for s in r1 if r1[s][0] is not None]
    answered = [s for s in r1 if r1[s][0] is not None]
    # names on more than one server of the group in the same round
    shared = []
    for rnd in (r1, r2):
        seen = Counter()
        for sid, reply in rnd.items():
            for n in {p.name.strip() for p in reply[1] if p.name and p.name.strip()}:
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
                if abs(d - gap_of(sid)) <= 20:
                    grew_ok += 1
                if d < 0:
                    went_back += 1
    pairs = [([p.duration for p in r1[s][1]], [p.duration for p in r2[s][1]], gap_of(s))
             for s in answered if r1[s][1] and r2.get(s, (None, []))[1]]
    timed = sum(len(x) for x, _, _ in pairs)
    durations = [p.duration for sid in answered for p in r1[sid][1]]
    return {
        "servers": len(servers), "answered": len(answered),
        "answered_twice": sum(1 for s in answered if r2.get(s, (None,))[0] is not None),
        "claimed": sum(claimed), "steam": sum(st or 0 for st in steam.values()),
        "list_entries": entries, "named": named,
        "names_shared_across_servers": shared,
        "turnover_in_gap": round(statistics.mean(turnover), 3) if turnover else None,
        "kept_names": kept,
        "time_grew_by_gap": round(grew_ok / kept, 3) if kept else None,
        "time_went_back": round(went_back / kept, 3) if kept else None,
        "median_time_change_s": round(statistics.median(deltas), 1) if deltas else None,
        "any_time_advanced": round(sum(times_matching(x, y, g) for x, y, g in pairs) / timed, 3) if timed else None,
        "any_time_frozen": round(sum(times_matching(x, y, 0) for x, y, _ in pairs) / timed, 3) if timed else None,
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
    # one line per suspect server, so a mixed group can be told apart (counts only)
    rep["per_server"] = []
    for name, servers in groups.items():
        for srv in servers if name != "control" else []:
            sid, ip, port, steam = srv
            c = compare([srv], {sid: r1[sid]}, {sid: r2[sid]}, gap)
            rep["per_server"].append([f"{ip}:{port}", c["claimed"] if c["answered"] else None, steam,
                                      c["list_entries"], c["named"], c["any_time_advanced"], c["any_time_frozen"]])
    # names on different addresses at the same moment
    by_group: dict[str, set] = {}
    suspect_ips: dict[str, set] = {}
    for name, servers in groups.items():
        for sid, ip, _, _ in servers:
            names = {p.name.strip() for p in r1[sid][1] if p.name and p.name.strip()}
            by_group.setdefault(name, set()).update(names)
            if name != "control":
                suspect_ips.setdefault(ip, set()).update(names)
    control = by_group.get("control", set())
    rep["names_also_on_control"] = {g: len(n & control) for g, n in by_group.items() if g != "control"}
    on_ips = Counter(n for names in suspect_ips.values() for n in names)
    rep["names_on_2plus_suspect_ips"] = sum(1 for c in on_ips.values() if c > 1)
    rep["distinct_suspect_names"] = len(on_ips)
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
