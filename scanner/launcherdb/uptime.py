"""Uptime: when each server was down, from every check including the quick ones.

One missed reply is usually the network, so a server counts as down only after two misses in a
row; the outage then runs from the first miss to the next reply. A miss is:

  - regular check: listed but no answer (unless Steam shows players on it), or no longer listed
    and not answering when asked directly (Steam's list leaves out servers that are up);
  - quick check: no answer. Servers whose last regular check went unanswered are left alone: some
    never answer us while Steam shows players on them;
  - SCUM and ARK can't be asked: a miss is not being on the game's own list. ARK rentals with a
    password are only on ours while they have players, so they aren't tracked at all.

When fewer than HEALTHY of the servers that were up answer a check, the fault is taken to be ours,
Steam's or a game update's, and that check is ignored for everyone.

server_uptime has a row per server that has ever answered, server_outages one per outage, kept for
good. Percentages are worked out when asked for (summary). Empty servers are only looked at every
2 hours (DayZ, Rust, 7DTD), so short outages there go unseen.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
from bisect import bisect_right

from . import config, db, steam

log = logging.getLogger(__name__)

HEALTHY = 0.8
HEALTHY_MIN = 50                      # servers needed to judge a check by
MAX_GAP = dt.timedelta(hours=5)       # misses further apart than this don't add up
ASK_UNLISTED = dt.timedelta(hours=24)  # an unlisted server that is down is still asked this long
MIN_COVER = dt.timedelta(hours=20)    # tracked for less: no percentage yet
WINDOWS = (("percent1d", 1), ("percent7d", 7), ("percent30d", 30))

# ARK: rentals with a password disappear from our list whenever they are empty (asa.keep)
_UNTRACKED = """s.is_official IS NOT TRUE AND EXISTS (SELECT 1 FROM server_state st
                WHERE st.server_id = s.id AND st.state->>'password' = 'true')""" if config.IS_ASA else "false"


def observe(conn, now: dt.datetime, seen: dict[int, bool], answered: set[int], kind: str, extra: dict | None = None):
    """Take in one check: `seen` = server id -> up; `answered` = those that replied to us."""
    with conn.cursor() as cur:
        cur.execute("SELECT server_id, first_miss, down_since FROM server_uptime WHERE server_id = ANY(%s)",
                    (list(seen),))
        known = {r[0]: r[1:] for r in cur.fetchall()}
        were_up = [s for s, (miss, _down) in known.items() if miss is None]
        ok = sum(1 for s in were_up if seen[s])
        rep = {"kind": kind, "were_up": len(were_up), "still_up": ok, **(extra or {})}
        if len(were_up) >= HEALTHY_MIN and ok < HEALTHY * len(were_up):
            conn.commit()
            log.warning("LAUNCHERDB_UPTIME %s", json.dumps(rep | {"ignored": True}, separators=(",", ":")))
            return rep | {"ignored": True}
        new, back, miss1, down = [], [], [], []
        for s, up in seen.items():
            row = known.get(s)
            if row is None:
                if up and s in answered:
                    new.append((s, now))
            elif up:
                if row[0] is not None:
                    back.append(s)
            elif row[1] is None:
                if row[0] is None or now - row[0] > MAX_GAP:
                    miss1.append(s)
                else:
                    down.append((s, row[0]))
        cur.executemany("INSERT INTO server_uptime (server_id, since) VALUES (%s, %s) ON CONFLICT DO NOTHING", new)
        cur.execute("UPDATE server_outages SET ended_at = %s WHERE ended_at IS NULL AND server_id = ANY(%s)", (now, back))
        ended = cur.rowcount
        cur.execute("UPDATE server_uptime SET first_miss = NULL, down_since = NULL WHERE server_id = ANY(%s)", (back,))
        cur.execute("UPDATE server_uptime SET first_miss = %s WHERE server_id = ANY(%s)", (now, miss1))
        cur.executemany("INSERT INTO server_outages (server_id, started_at) VALUES (%s, %s) ON CONFLICT DO NOTHING", down)
        cur.execute("UPDATE server_uptime SET down_since = first_miss WHERE server_id = ANY(%s)", ([s for s, _ in down],))
    conn.commit()
    rep |= {"new": len(new), "missed_once": len(miss1), "went_down": len(down), "came_back": ended}
    if kind == "regular":
        rep["feed"] = distribution(conn, now)
    log.info("LAUNCHERDB_UPTIME %s", json.dumps(rep, separators=(",", ":")))
    return rep


async def after_regular(conn, results, now: dt.datetime) -> dict | None:
    """After a regular check is stored. Never fails the check."""
    from . import scan
    try:
        with conn.cursor() as cur:
            if config.IS_ASA:
                cur.execute(f"DELETE FROM server_outages o USING servers s WHERE s.id = o.server_id AND {_UNTRACKED}")
                cur.execute(f"DELETE FROM server_uptime u USING servers s WHERE s.id = u.server_id AND {_UNTRACKED}")
            cur.execute(f"SELECT id FROM servers s WHERE excluded IS NOT NULL OR ({_UNTRACKED})")
            skip = {r[0] for r in cur.fetchall()}
            cur.execute("""SELECT s.id, host(s.ip), s.query_port FROM server_uptime u JOIN servers s ON s.id = u.server_id
                           WHERE u.down_since IS NULL OR u.down_since > %s""", (now - ASK_UNLISTED,))
            tracked = cur.fetchall()
        conn.commit()
        seen, answered = {}, set()
        for r in results:
            if r.server_id is not None and r.server_id not in skip:
                seen[r.server_id] = r.info is not None or (r.listed.players or 0) > 0
                if r.info is not None:
                    answered.add(r.server_id)
        gone = [t for t in tracked if t[0] not in seen and t[0] not in skip]
        ask = [(sid, scan.Result(steam.ListedServer(ip, port, None, None, "", "", "", 0, 0, ""))) for sid, ip, port in gone]
        if not config.LIST_ONLY:
            await scan._paced(ask, lambda x: scan._query_server(x[1], want_rules=False),   # noqa: SLF001
                              config.QUERY_RATE * 2, config.QUERY_CONCURRENCY)
        for sid, res in ask:
            seen[sid] = not config.LIST_ONLY and res.info is not None
        return observe(conn, now, seen, answered, "regular",
                       {"unlisted": len(gone), "unlisted_up": sum(seen[s] for s, _ in ask)})
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Uptime tracking failed")
        return None


def after_quick(conn, items, now: dt.datetime, kind: str) -> None:
    """items: (server id, Result, own count at the last regular check or None if it didn't answer)."""
    try:
        seen = {sid: res.info is not None for sid, res, own in items if res.info is not None or own is not None}
        observe(conn, now, seen, {s for s, up in seen.items() if up}, kind)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Uptime tracking failed")


# ---- figures

def _down(outages, start: dt.datetime, now: dt.datetime) -> dt.timedelta:
    return sum((min(b or now, now) - max(a, start) for a, b in outages if (b or now) > start and a < now), dt.timedelta())


def percent(since: dt.datetime, outages, now: dt.datetime, days: int) -> float | None:
    """Share of the last `days` it was up, from `since` if that is later."""
    if now - since < MIN_COVER:
        return None
    start = max(since, now - dt.timedelta(days=days))
    return round(100 * (1 - _down(outages, start, now) / (now - start)), 2)


def summary(since: dt.datetime, outages: list[tuple[dt.datetime, dt.datetime | None]], now: dt.datetime,
            basis: str = "answers") -> dict:
    """`outages`: (start, end or None), any order."""
    def ms(t):
        return int(t.timestamp() * 1000) if t else None
    last = max(outages, default=None, key=lambda o: o[0])
    return {
        **{name: percent(since, outages, now, d) for name, d in WINDOWS},
        "daysCovered": round(min((now - since) / dt.timedelta(days=1), 30), 1),
        "outages30d": sum(1 for a, b in outages if (b or now) > now - dt.timedelta(days=30)),
        "lastOutage": last and {"from": ms(last[0]), "to": ms(last[1]),
                                "minutes": round(((last[1] or now) - last[0]).total_seconds() / 60)},
        # what "up" means: answered our checks, or was on the game's own server list
        "basis": basis,
    }


def distribution(conn, now: dt.datetime) -> dict:
    """7-day uptime across the servers in the launcher feed."""
    with conn.cursor() as cur:
        cur.execute("""SELECT u.server_id, u.since FROM server_uptime u JOIN server_current c USING (server_id)
                       WHERE c.trust_score IS NULL OR c.trust_score >= 50""")
        since = dict(cur.fetchall())
        cur.execute("""SELECT server_id, started_at, ended_at FROM server_outages
                       WHERE ended_at IS NULL OR ended_at > %s - interval '7 days'""", (now,))
        outs: dict[int, list] = {}
        for s, a, b in cur.fetchall():
            outs.setdefault(s, []).append((a, b))
    conn.commit()
    p = sorted(x for s, t in since.items() if (x := percent(t, outs.get(s, ()), now, 7)) is not None)
    if not p:
        return {"servers": 0}
    return {"servers": len(p), "median": p[len(p) // 2], "100": sum(x == 100 for x in p),
            "99-100": sum(99 <= x < 100 for x in p), "95-99": sum(95 <= x < 99 for x in p),
            "80-95": sum(80 <= x < 95 for x in p), "under_80": sum(x < 80 for x in p)}


# ---- start from the checks already stored

def streaks(times: list[dt.datetime], ups: set[int], quick: list[dt.datetime], good: list[bool]) -> tuple | None:
    """One server's history: (since, first_miss, down_since, [(start, end)]). `times`: every regular
    check; `ups`: indexes at which it was up; `quick`: times it answered a quick check, in order."""
    if not ups:
        return None
    first = min(ups)
    since, miss, down, last_t, out = times[first], None, None, None, []
    for i in range(first, len(times)):
        if not good[i]:
            continue
        t = times[i]
        if miss is not None:   # a quick reply since the last miss: it was back then
            j = bisect_right(quick, last_t)
            if j < len(quick) and quick[j] < t:
                if down:
                    out.append((down, quick[j]))
                miss = down = None
        if i in ups:
            if down:
                out.append((down, t))
            miss = down = None
        elif miss is None or (down is None and t - miss > MAX_GAP):
            miss = t
        elif down is None:
            down = miss
        last_t = t
    if down:
        out.append((down, None))
    return since, miss, down, out


def backfill(conn) -> dict | None:
    """One-off: outages from stored checks. A server missing from a past check counts as a miss: it
    can't be asked any more."""
    if db.meta_get(conn, "uptime_backfill"):
        return None
    t0 = time.monotonic()
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT checked_at FROM player_checks ORDER BY 1")
        times = [r[0] for r in cur.fetchall()]
        index = {t: i for i, t in enumerate(times)}
        cur.execute("SELECT server_id, array_agg(checked_at ORDER BY checked_at) FROM quick_checks GROUP BY 1")
        quick = dict(cur.fetchall())

        def servers():
            with conn.cursor(name="uptime_history") as big:
                big.itersize = 2000
                big.execute(f"""SELECT p.server_id, array_agg(p.checked_at) FROM player_checks p
                                JOIN servers s ON s.id = p.server_id
                                WHERE s.excluded IS NULL AND NOT ({_UNTRACKED})
                                  AND (p.online OR coalesce(p.steam_players, 0) > 0)
                                GROUP BY 1 HAVING bool_or(p.online)""")
                for sid, ats in big:
                    yield sid, {index[t] for t in ats}
        both, before = [0] * len(times), [0] * len(times)
        for _sid, ups in servers():
            for i in ups:
                if i + 1 < len(times):
                    before[i + 1] += 1
                    both[i + 1] += (i + 1) in ups
        good = [n < HEALTHY_MIN or b >= HEALTHY * n for b, n in zip(both, before)]
        rows, outs = [], []
        for sid, ups in servers():
            since, miss, down, o = streaks(times, ups, quick.get(sid, []), good)
            rows.append((sid, since, miss, down))
            outs += [(sid, a, b) for a, b in o]
        cur.executemany("""INSERT INTO server_uptime (server_id, since, first_miss, down_since)
                           VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""", rows)
        cur.executemany("""INSERT INTO server_outages (server_id, started_at, ended_at)
                           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""", outs)
    db.meta_set(conn, "uptime_backfill", "1")   # commits it all
    rep = {"servers": len(rows), "checks": len(times), "ignored": [str(t)[:16] for t, g in zip(times, good) if not g][:20],
           "outages": len(outs), "down_now": sum(1 for r in rows if r[3]), "seconds": round(time.monotonic() - t0, 1)}
    log.info("Uptime history from stored checks: %s", json.dumps(rep))
    return rep
