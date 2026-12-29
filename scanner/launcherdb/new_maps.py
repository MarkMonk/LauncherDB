"""New DayZ maps: spotted when their first servers appear, then followed day by day (hub #33).

Everything is worked out from what we keep anyway (server_snapshots, check_totals, server_mod_lists), once
a day, over the last WINDOW days. Servers count as in the launcher feed: visible, not a duplicate, trust 50+.
Players are averages over all checks of a day, so a map's figure is how many people play it at a typical moment.

  launch      when a map first averages LAUNCH players: the first day from then on with at least a quarter of its
              best day in the following two weeks, as the evening before a launch can be busy too. Test servers
              often run for weeks before, so the first server isn't the launch. Maps that were already that busy
              when our history starts are left out.
  map mod     the Workshop mod the map comes with: on most of its servers, and named like the map or hardly
              used anywhere else. Its publishing date tells a new map from an old one that came back.
  launched    only maps whose mod was published at most NEW_MOD days before. Older: returning. No mod found:
              unclear, often one community's own map that has been around for long. Both owner only.
  spotted     new maps that haven't launched yet. May be somebody's private test, so owner only.
  days        COLUMNS, from the launch on. full_pct: players against the slots of servers that had players.
              peak: the busiest check. The last day is yesterday.
  servers_from   servers that ran another map before, by that map, and servers we first saw at most
              FRESH days before they ran this one
  siblings    the other servers of the communities behind the map (each with SIB_SHARE of its players in the first
              week): players and share of all DayZ players in the week before the launch and the week from it. A
              community known only by a word in its names counts up to SIB_MOST servers: more is a common word,
              unless half the map's players are on its servers (then up to SIB_BIG). Owner only.
  other_maps  the same for the maps whose share moved most, of those with LAUNCH players before or after
Shares, not player numbers, say whether others lost: holidays move everybody. What happened after a launch
isn't proof that the launch caused it.

LAUNCHERDB_MAPS after every regular check. GET /v1/stats/new-maps (public part), /v1/dayz/admin/new-maps (all).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections import Counter, defaultdict

from . import db

log = logging.getLogger(__name__)

VERSION = "3"           # raise when the rules change: the report is worked out again
WINDOW = 120
FOLLOW = 90             # days a launch stays in the report
LAUNCH = 20             # average players; about 40 of 620 maps have that many
BEST_DAYS, BEST_PART = 14, 0.25
SETTLE = 2              # first days of our history, which can't tell what is new
NEW_MOD = 180
FRESH = 3
WEEK, MIN_DAYS = 7, 2   # days before and after the launch that are compared; fewer than MIN_DAYS: no comparison
SIB_SHARE, SIB_MOST, SIB_HALF, SIB_BIG = 0.05, 40, 0.5, 400
TOP_MODS, TOP_SERVERS, TOP_MAPS, TOP_SPOTTED = 20, 5, 5, 30
MOD_SHARE, MOD_OWN = 0.7, 0.5
COLUMNS = ("day", "date", "servers", "with_players", "players", "peak", "full_pct", "queue_peak")
PRIVATE = ("siblings",)

_VISIBLE = """s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'
              AND coalesce(s.trust_score, 100) >= 50"""
_DAY = dt.timedelta(days=1)


def _plain(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def map_mod(name: str, servers: int, on_map: dict[int, int], anywhere: dict[int, int], titles: dict[int, str]) -> int | None:
    """The map's own mod. servers: how many of the map's servers we know the mods of."""
    common = [m for m, n in on_map.items() if n >= MOD_SHARE * servers]
    key = _plain(name)
    named = [m for m in common if len(key) >= 3 and key in _plain(titles.get(m))]
    # A single server can have several mods nobody else has, so without the name it takes three servers.
    pick = named or [m for m in common if servers >= 3 and on_map[m] >= MOD_OWN * anywhere.get(m, on_map[m])]
    return max(pick, key=lambda m: (on_map[m] / max(anywhere.get(m, 0), on_map[m]), on_map[m], -m)) if pick else None


def _period(series: dict[dt.date, float], total: dict[dt.date, float], days: list[dt.date]) -> dict:
    players, everybody = sum(series.get(d, 0) for d in days), sum(total[d] for d in days)
    return {"players": round(players / len(days), 1), "share_pct": round(100 * players / everybody, 2) if everybody else None}


def _origins(cur, name: str, since: dt.date) -> dict:
    """Where the map's servers come from: those that had a day with at least one player on average."""
    cur.execute(f"""
        WITH mine AS (SELECT n.server_id, min(n.date) AS day FROM server_snapshots n JOIN servers s ON s.id = n.server_id
                      WHERE n.map_name = %(m)s AND n.date >= %(since)s AND n.players_sum >= n.checks AND {_VISIBLE} GROUP BY 1)
        SELECT before.map_name, s.first_seen::date >= mine.day - %(fresh)s, count(*)
        FROM mine JOIN servers s ON s.id = mine.server_id
        LEFT JOIN LATERAL (SELECT n.map_name FROM server_snapshots n
                           WHERE n.server_id = mine.server_id AND n.date < mine.day AND n.map_name <> %(m)s
                           ORDER BY n.date DESC LIMIT 1) before ON true
        GROUP BY 1, 2""", {"m": name, "since": since, "fresh": FRESH})
    maps, fresh, rest = Counter(), 0, 0
    for before, new, n in cur.fetchall():
        if before:
            maps[before] += n
        elif new:
            fresh += n
        else:
            rest += n
    return {"new_servers": fresh, "switched": sum(maps.values()), "from_maps": [list(x) for x in maps.most_common(TOP_MAPS)],
            "not_known": rest}


def _siblings(cur, name: str, launch: dt.date, before: list[dt.date], after: list[dt.date], checks, total) -> dict | None:
    """Other servers of the communities (same Discord or distinctive word in the name) behind the map."""
    from .wipes import owner
    cur.execute(f"""SELECT s.id, s.current_name, s.discord,
                           EXISTS (SELECT 1 FROM server_snapshots n WHERE n.server_id = s.id AND n.map_name = %(m)s
                                   AND n.date <= %(end)s),
                           (SELECT coalesce(sum(n.players_sum), 0)::float FROM server_snapshots n
                            WHERE n.server_id = s.id AND n.map_name = %(m)s AND n.date BETWEEN %(start)s AND %(end)s)
                    FROM servers s WHERE s.last_seen >= %(from)s AND {_VISIBLE}""",
                {"m": name, "start": launch, "end": after[-1], "from": before[0]})
    rows = [(sid, owner(sid, n, discord, None), ever, played) for sid, n, discord, ever, played in cur.fetchall()]
    size, on_map = Counter(o for _, o, _, _ in rows), Counter()
    for _, o, _, played in rows:
        on_map[o] += played
    everybody = sum(on_map.values())
    big = [(o, n) for o, n in on_map.most_common() if n and n >= SIB_SHARE * everybody and not o.startswith("id:")]
    who = {o for o, n in big if not (o.startswith("name:") and size[o] > (SIB_BIG if n >= SIB_HALF * everybody else SIB_MOST))}
    names = {"names": [[o, size[o], o in who] for o, _ in big]}     # community, its servers, counted or not
    others = [sid for sid, o, ever, _ in rows if o in who and not ever]
    if not others:
        return {"communities": len(who), "servers": 0, **names}
    cur.execute("""SELECT date, sum(players_sum) FROM server_snapshots
                   WHERE server_id = ANY(%s) AND date BETWEEN %s AND %s GROUP BY 1""", (others, before[0], after[-1]))
    series = {d: float(n) / checks[d] for d, n in cur.fetchall() if checks.get(d)}
    return {"communities": len(who), "servers": len(others), "before": _period(series, total, before),
            "after": _period(series, total, after), **names}


def _mods(cur, day: dt.date, maps: list[str]) -> tuple[dict, dict, dict]:
    """Per map, the mod lists of its servers on or shortly before `day`; how often each mod runs anywhere; mod details."""
    cur.execute(f"""SELECT DISTINCT ON (l.server_id) l.server_id, n.map_name, l.mod_ids
                    FROM server_mod_lists l JOIN servers s ON s.id = l.server_id
                    JOIN server_snapshots n ON n.server_id = l.server_id AND n.date = %s AND n.answered_checks > 0
                    WHERE l.to_date >= %s AND {_VISIBLE} ORDER BY l.server_id, l.from_date DESC""", (day, day - 2 * _DAY))
    lists, anywhere = defaultdict(list), Counter()
    for _, name, ids in cur.fetchall():
        ids = set(ids)
        anywhere.update(ids)
        if name in maps:
            lists[name].append(ids)
    wanted = {m for v in lists.values() for ids in v for m in ids}
    cur.execute("""SELECT workshop_id, coalesce(title, name_on_servers), created_at FROM mods WHERE workshop_id = ANY(%s)""",
                (list(wanted),))
    return lists, anywhere, {i: (t or str(i), c) for i, t, c in cur.fetchall()}


def report(conn, today: dt.date) -> dict:
    with conn.cursor() as cur:
        cur.execute(f"""SELECT n.date, coalesce(n.map_name, ''), count(*) FILTER (WHERE n.answered_checks > 0 OR n.players_sum > 0),
                               count(*) FILTER (WHERE n.players_sum > 0), sum(n.players_sum)::float,
                               coalesce(sum(n.max_players) FILTER (WHERE n.players_sum > 0), 0), max(n.queue_peak), max(n.checks)
                        FROM server_snapshots n JOIN servers s ON s.id = n.server_id
                        WHERE n.date >= %s AND n.date < %s AND {_VISIBLE} GROUP BY 1, 2""", (today - WINDOW * _DAY, today))
        rows = cur.fetchall()
        if not rows:
            return {"launched": [], "returning": [], "unclear": [], "spotted": []}
        checks: dict[dt.date, int] = defaultdict(int)      # checks a day had: a server is missing from some
        for day, *_, n in rows:
            checks[day] = max(checks[day], n)
        maps: dict[str, dict[dt.date, tuple]] = defaultdict(dict)
        total: dict[dt.date, float] = defaultdict(float)
        for day, name, servers, busy, players, slots, queue, _ in rows:
            avg = players / checks[day]
            total[day] += avg
            if name:
                maps[name][day] = (servers, busy, avg, slots, queue)
        first_day, last_day = min(checks), max(checks)
        ready = first_day + SETTLE * _DAY

        launched, quiet = {}, []
        for name, days in maps.items():
            busy = next((d for d in sorted(days) if days[d][2] >= LAUNCH), None)
            if busy and busy >= ready:
                best = max(v[2] for d, v in days.items() if 0 <= (d - busy).days < BEST_DAYS)
                launch = next(d for d in sorted(days) if d >= busy and days[d][2] >= BEST_PART * best)
                if (last_day - launch).days < FOLLOW:
                    launched[name] = launch
            elif busy is None and days.get(last_day, (0,))[0]:
                quiet.append(name)
        lists, anywhere, details = _mods(cur, last_day, [*launched, *quiet])

        def own_mod(name: str) -> tuple[int | None, dict | None, dt.date | None]:
            on_map = Counter(m for ids in lists[name] for m in ids)
            mod = map_mod(name, len(lists[name]), on_map, anywhere, {m: details[m][0] for m in on_map if m in details})
            if mod is None:
                return None, None, None
            title, made = details[mod]
            made = made.date() if made else None
            return mod, {"id": str(mod), "name": title, "published": made.isoformat() if made else None}, made

        rank = sorted(maps, key=lambda m: -maps[m].get(last_day, (0, 0, 0))[2])
        out: dict = {"launched": [], "returning": [], "unclear": [], "spotted": []}
        for name, launch in sorted(launched.items(), key=lambda x: (x[1], x[0]), reverse=True):
            days = maps[name]
            mod, mod_out, made = own_mod(name)
            group = "unclear" if made is None else "launched" if (launch - made).days <= NEW_MOD else "returning"
            seen = min(d for d in days if days[d][0] or days[d][2])
            head = {"map": name, "launch": launch.isoformat(), "first_seen": seen.isoformat(),
                    "first_seen_is_history_start": seen == first_day, "mod": mod_out}
            now = days.get(last_day, (0, 0, 0.0, 0, None))
            if group != "launched":
                out[group].append({**head, "servers": now[0], "players": round(now[2], 1)})
                continue
            cur.execute("""SELECT d, max(p) FROM (SELECT (checked_at AT TIME ZONE 'UTC')::date AS d, checked_at, sum(players) AS p
                                                  FROM check_totals WHERE dim = 'map' AND value = %s AND checked_at >= %s
                                                  GROUP BY 1, 2) x GROUP BY 1""", (name, launch))
            peaks = dict(cur.fetchall())
            series, day = [], launch
            while day <= last_day:
                if day in checks:
                    servers, busy, avg, slots, queue = days.get(day, (0, 0, 0.0, 0, None))
                    series.append([(day - launch).days, day.isoformat(), servers, busy, round(avg, 1), peaks.get(day),
                                   round(100 * avg / slots) if slots else None, queue])
                day += _DAY
            on_map = Counter(m for ids in lists[name] for m in ids)
            cur.execute(f"""SELECT s.id, s.current_name, n.players_sum::float, n.max_players FROM server_snapshots n
                            JOIN servers s ON s.id = n.server_id
                            WHERE n.date = %s AND n.map_name = %s AND n.players_sum > 0 AND {_VISIBLE}
                            ORDER BY 3 DESC, 1 LIMIT %s""", (last_day, name, TOP_SERVERS))
            top = [[i, n, round(p / checks[last_day], 1), slots] for i, n, p, slots in cur.fetchall()]
            rep = {**head, "days": series,
                   "now": {"servers": now[0], "with_players": now[1], "players": round(now[2], 1),
                           "rank": rank.index(name) + 1, "share_pct": round(100 * now[2] / total[last_day], 2) if total[last_day] else None},
                   "servers_from": _origins(cur, name, seen),
                   "top_servers": top,
                   "mod_lists": len(lists[name]),
                   "mods": [[str(m), details[m][0], n] for m, n in sorted(on_map.items(), key=lambda x: (-x[1], x[0]))
                            if m != mod and m in details][:TOP_MODS]}
            out["launched"].append(rep)
            before = [d for i in range(WEEK, 0, -1) if (d := launch - i * _DAY) in checks]
            after = [d for i in range(WEEK) if (d := launch + i * _DAY) in checks]
            if min(len(before), len(after)) >= MIN_DAYS:
                rep["compared"] = {"before": [before[0].isoformat(), before[-1].isoformat()],
                                   "after": [after[0].isoformat(), after[-1].isoformat()]}
                moved = []
                for other, d in maps.items():
                    if other == name or other in quiet:     # a map still being tested is nobody's business
                        continue
                    avg = {k: v[2] for k, v in d.items()}
                    a, b = _period(avg, total, before), _period(avg, total, after)
                    if max(a["players"], b["players"]) >= LAUNCH:
                        moved.append([other, a["players"], b["players"], a["share_pct"], b["share_pct"]])
                moved.sort(key=lambda r: (r[4] or 0) - (r[3] or 0))
                rep["other_maps"] = {"columns": ["map", "players_before", "players_after", "share_before", "share_after"],
                                     "lost": [r for r in moved[:TOP_MAPS] if (r[4] or 0) < (r[3] or 0)],
                                     "gained": [r for r in moved[::-1][:TOP_MAPS] if (r[4] or 0) > (r[3] or 0)]}
                rep["siblings"] = _siblings(cur, name, launch, before, after, checks, total)
        for name in quiet:
            mod, mod_out, made = own_mod(name)
            if made and (today - made).days <= NEW_MOD:
                days = maps[name]
                out["spotted"].append({"map": name, "first_seen": min(d for d in days if days[d][0]).isoformat(), "mod": mod_out,
                                       "servers": days[last_day][0], "players": round(days[last_day][2], 1)})
        out["spotted"] = sorted((r for r in out["spotted"] if r["players"]), key=lambda r: (-r["players"], r["map"]))[:TOP_SPOTTED]
        return {"history_from": first_day.isoformat(), "until": last_day.isoformat(), "maps": len(maps), "columns": list(COLUMNS), **out}


def public(rep: dict) -> dict:
    """What anybody may see: launched maps without the figures about single communities."""
    keep = ("history_from", "until", "columns")
    return {**{k: rep.get(k) for k in keep}, "computed": rep.get("computed"),
            "maps": [{k: v for k, v in m.items() if k not in PRIVATE} for m in rep.get("launched", [])]}


def run_and_log(conn, now: dt.datetime) -> dict | None:
    """After every regular check. Never fails the check."""
    try:
        text = db.meta_get(conn, "new_maps")
        rep = json.loads(text) if text else None
        if not rep or rep["computed"] != now.date().isoformat() or rep["rules"] != VERSION:
            t0 = time.monotonic()
            rep = {"computed": now.date().isoformat(), "rules": VERSION, **report(conn, now.date())}
            conn.commit()
            rep["seconds"] = round(time.monotonic() - t0, 1)
            db.meta_set(conn, "new_maps", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        log.info("LAUNCHERDB_MAPS %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("New map report failed")
        return None
