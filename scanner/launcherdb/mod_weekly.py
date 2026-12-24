"""The figures behind the public weekly DayZ mod report, in one log line.

Worked out once a day from our own history and logged after every regular check as
LAUNCHERDB_MODWEEKLY (the log only reaches back a few hours), so an edition can be written on any
day without the owner key. Servers count as in the launcher feed: visible, not a duplicate, trust
50+, seen in the last 2 days (for the week before: seen then).

  days         the two days compared: yesterday (complete) and 7 days before it
  now, before  servers whose mod list we read that day, different mods, median mods a server, and
               players: the sum of each server's average over the 7 days up to that day (honest
               counts, offline checks as 0)
  most_used    [id, name, servers, servers before, players, players before]
  gaining, losing   by change in share of servers (so reading more lists isn't growth); the same
               columns plus servers that added / dropped it, counted on servers read both days
  players_up, players_down   the same columns, by change in average players
  new_mods     published in the last 14 days: [id, name, servers, players, published]
  outdated     servers on an older version than the Workshop's, now; removed: mods no longer there
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
import time
from collections import Counter, defaultdict

from . import db

log = logging.getLogger(__name__)

VERSION = "1"
DAYS = 7
MIN_SERVERS = 30       # a mover is on at least this many servers on one of the two days
TOP = 10
CAP = 10000
NEW_DAYS = 14

_VISIBLE = """excluded IS NULL AND main_server_id IS NULL AND override IS DISTINCT FROM 'fake'
              AND coalesce(trust_score, 100) >= 50"""


def _day(cur, day: dt.date) -> tuple[dict[int, list[int]], dict[int, float]]:
    """(server -> its mods that day, server -> average players over the 7 days up to it)."""
    cur.execute(f"""SELECT l.server_id, l.mod_ids FROM server_mod_lists l JOIN servers s ON s.id = l.server_id
                    WHERE %s BETWEEN l.from_date AND l.to_date AND l.mod_ids <> '{{}}' AND {_VISIBLE}""", (day,))
    lists = {sid: list(dict.fromkeys(m)) for sid, m in cur.fetchall()}
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), dt.timezone.utc)
    cur.execute("""
        SELECT server_id, avg(LEAST(coalesce(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                   ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END, 0), %s))::float
        FROM player_checks WHERE checked_at >= %s AND checked_at < %s GROUP BY server_id""",
                (CAP, end - dt.timedelta(days=DAYS), end))
    return lists, dict(cur.fetchall())


def _totals(lists, players) -> dict:
    return {"servers": len(lists), "mods": len({m for v in lists.values() for m in v}),
            "median_mods": statistics.median(len(v) for v in lists.values()) if lists else None,
            "players": round(sum(players.get(s, 0) for s in lists)),
            "on_one_server": sum(1 for n in Counter(m for v in lists.values() for m in v).values() if n == 1)}


def report(conn, now: dt.datetime) -> dict | None:
    t0 = time.monotonic()
    last = now.date() - dt.timedelta(days=1)
    first = last - dt.timedelta(days=DAYS)
    with conn.cursor() as cur:
        a, pa = _day(cur, first)
        b, pb = _day(cur, last)
        if not a or not b:
            return None
        na, nb = Counter(m for v in a.values() for m in v), Counter(m for v in b.values() for m in v)
        wa, wb = defaultdict(float), defaultdict(float)
        for lists, players, out in ((a, pa, wa), (b, pb, wb)):
            for s, mods in lists.items():
                for m in mods:
                    out[m] += players.get(s, 0)
        added, dropped = Counter(), Counter()
        for s in a.keys() & b.keys():
            x, y = set(a[s]), set(b[s])
            added.update(y - x)
            dropped.update(x - y)
        cur.execute("""SELECT workshop_id, coalesce(nullif(title, ''), nullif(name_on_servers, ''), workshop_id::text),
                              status, created_at FROM mods WHERE workshop_id = ANY(%s)""", (list(na.keys() | nb.keys()),))
        mods = {r[0]: r[1:] for r in cur.fetchall()}
        cur.execute(f"""
            SELECT s.id, u.mod_id, c.current_since < %s - interval '48 hours'
            FROM servers s CROSS JOIN LATERAL unnest(s.mods_outdated) AS u(mod_id)
            LEFT JOIN mod_current c ON c.mod_id = u.mod_id
            WHERE {_VISIBLE} AND s.last_seen > %s - interval '2 days'""", (now, now))
        old = cur.fetchall()

    def name(m):
        return mods.get(m, (str(m),))[0][:50]

    def row(m):
        return [m, name(m), nb[m], na[m], round(wb[m]), round(wa[m])]
    share = {m: nb[m] / len(b) - na[m] / len(a) for m in na.keys() | nb.keys() if max(na[m], nb[m]) >= MIN_SERVERS}
    by_share = sorted(share, key=lambda m: -share[m])
    by_players = sorted(share, key=lambda m: wa[m] - wb[m])
    fresh = [m for m in nb if mods.get(m) and mods[m][2] and mods[m][2] > now - dt.timedelta(days=NEW_DAYS)]
    behind = Counter(m for _s, m, _o in old)
    gone = [m for m in nb if mods.get(m) and mods[m][1] in ("removed", "banned")]
    return {
        "computed": now.isoformat(timespec="minutes"), "version": VERSION, "days": [last.isoformat(), first.isoformat()],
        "now": _totals(b, pb), "before": _totals(a, pa), "read_both_days": len(a.keys() & b.keys()),
        "most_used": [row(m) for m, _ in nb.most_common(TOP + 5)],
        "gaining": [row(m) + [added[m], dropped[m]] for m in by_share[:TOP] if share[m] > 0],
        "losing": [row(m) + [added[m], dropped[m]] for m in by_share[::-1][:TOP] if share[m] < 0],
        "players_up": [row(m) for m in by_players[:TOP] if wb[m] > wa[m]],
        "players_down": [row(m) for m in by_players[::-1][:TOP] if wb[m] < wa[m]],
        "new_mods": [[m, name(m), nb[m], round(wb[m]), mods[m][2].date().isoformat()]
                     for m in sorted(fresh, key=lambda m: -nb[m])[:TOP]],
        "outdated": {"servers": len({s for s, *_ in old}), "over_48h": len({s for s, _m, o in old if o}),
                     "usually_with_players": len({s for s, *_ in old if pb.get(s, 0) >= 1}),
                     "top": [[m, name(m), n, nb[m]] for m, n in behind.most_common(TOP)]},
        "removed": {"mods": len(gone), "servers": sum(1 for v in b.values() if set(v) & set(gone)),
                    "top": [[m, name(m), nb[m]] for m in sorted(gone, key=lambda m: -nb[m])[:5]]},
        "seconds": round(time.monotonic() - t0, 1),
    }


def run_and_log(conn, now: dt.datetime) -> None:
    """Never fails the check it follows."""
    try:
        text = db.meta_get(conn, "mod_weekly")
        rep = json.loads(text) if text else None
        if not rep or rep["version"] != VERSION or rep["computed"][:10] != now.date().isoformat():
            rep = report(conn, now)
            conn.commit()
            if rep is None:
                return
            db.meta_set(conn, "mod_weekly", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        log.info("LAUNCHERDB_MODWEEKLY %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Weekly mod figures failed")
