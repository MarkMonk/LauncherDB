"""Game updates: how fast servers move to a new version, and what an update costs in servers and players.

version_checks keeps one row per version per regular check (visible servers that answered), for good,
from 25 Dec 2026. Older updates are read from server_snapshots, which has each server's version by day.

An update is a version newer than any before it that reaches REACH of the answering servers; it starts
at the first check (or day) where FIRST_SHARE of them, at least FIRST_MIN, run it: Rust has some 20 test
servers (0.3%) on the next version a week or more before everyone else. Release candidates
and unreadable versions don't count. Running a newer version still counts as having updated.

Followed per update, for servers that had players in the week before it:
  - on the new version / still on an older one / not answering, at the end of day 0, 1, 2, 3 and 7.
    silent_usual is the same "not answering" figure for a week earlier: servers disappear all the time,
    so only the difference can be the update's doing;
  - the same by hosting company at the end of day 1;
  - average players on days 1 to 3 against the same weekdays a week earlier. Holidays, wipes and new
    content move players too, so this is what happened after an update, not proof that it caused it.
With checks from before the update: hours until 50, 80 and 90% of all answering servers had it, and the
newest update's progress check by check (its own meta key, worked out after every check).

DayZ: how many of the mods in use (on MOD_MIN servers the day before) got a Workshop update by the end of
day 0, 1, 3 and 7, against the same from four days in the five weeks before (usual), and which: quick (day 0 or 1)
and later (day 2 to MOD_DAYS), the most used first. Many mods don't need an update, and a later one can be
about something else, so "later" is not proof that a mod was broken until then.

Worked out once a day and when a new update shows up; LAUNCHERDB_UPDATES after every regular check.
GET /v1/stats/updates (public, without hosting companies), /v1/{game}/admin/updates (all).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections import defaultdict

from . import config, db

log = logging.getLogger(__name__)

VERSION = "4"            # raise when the rules change: the report is worked out again
REACH = 0.10
FIRST_SHARE, FIRST_MIN = 0.05, 5
STEPS = (0, 1, 2, 3, 7)
HOST_MIN = 20
MOD_MIN, MOD_DAYS, MOD_TOP, MOD_WEEKS, MOD_READY = 20, 14, 10, 4, 3
PROGRESS_DAYS, PROGRESS_GAP = 7, 2      # the newest update, one point every two hours
PRIVATE = ("hosts_day1",)               # not for the public: which hosting company is slow
_NUMS = re.compile(r"^\d+(?:\.\d+)*$")


def key(version: str | None) -> tuple[int, ...] | None:
    """Sortable version; 42.22 and 42.22.0 are the same. None: a test build or not a version."""
    v = (version or "").strip()
    if not _NUMS.match(v) or len(v) > 40 or (config.IS_PZ and v == "1.0.0.0"):
        return None
    k = [int(x) for x in v.split(".")]
    while len(k) > 1 and k[-1] == 0:
        k.pop()
    return tuple(k)


def record(conn, now: dt.datetime) -> None:
    """The versions running at this check, from server_current (just rebuilt)."""
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO version_checks (checked_at, version, servers, with_players, players)
                       SELECT %s, left(coalesce(version, ''), 60), count(*), count(*) FILTER (WHERE players > 0),
                              coalesce(sum(LEAST(players, 10000)), 0)
                       FROM server_current WHERE online GROUP BY 2 ON CONFLICT DO NOTHING""", (now,))
    conn.commit()


def _merge(rows) -> dict[tuple, int]:
    out: dict[tuple, int] = defaultdict(int)
    for version, n in rows:
        if (k := key(version)) is not None:
            out[k] += n
    return out


def find(days: list[tuple[dt.date, dict[tuple, int]]]) -> list[dict]:
    """[(day, {version key: servers})], oldest first -> updates [{key, start, replaced, from_start}]."""
    out: list[dict] = []
    newest = None
    first: dict[tuple, dt.date] = {}
    for i, (day, counts) in enumerate(days):
        total = sum(counts.values())
        if not total:
            continue
        for k, n in counts.items():
            if n >= max(FIRST_MIN, FIRST_SHARE * total):
                first.setdefault(k, day)
        big = sorted(k for k, n in counts.items() if n >= max(FIRST_MIN, REACH * total))
        if newest is None:
            newest = big[-1] if big else None      # what was running when we started: not an update
            continue
        for k in big:
            if k > newest:
                out.append({"key": k, "start": first[k], "replaced": newest, "from_start": first[k] == days[0][0]})
                newest = k
    return out


_VISIBLE = "s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'"

_COHORT = f"""
CREATE TEMP TABLE update_cohort ON COMMIT DROP AS
SELECT n.server_id, coalesce(max(i.provider), '(not identified)') AS host
FROM server_snapshots n JOIN servers s ON s.id = n.server_id LEFT JOIN ip_info i ON i.ip = s.ip
WHERE n.date BETWEEN %(day)s::date - 7 AND %(day)s::date - 1 AND {_VISIBLE}
  AND NOT (%(asa)s AND EXISTS (SELECT 1 FROM server_snapshots p WHERE p.server_id = s.id AND p.password))
GROUP BY n.server_id
HAVING sum(n.players_sum) > 0 AND max(n.date) FILTER (WHERE n.answered_checks > 0) >= %(day)s::date - 2
"""


def _cohort(cur, day: dt.date) -> int:
    cur.execute("DROP TABLE IF EXISTS update_cohort")
    cur.execute(_COHORT, {"day": day, "asa": config.IS_ASA})
    cur.execute("SELECT count(*) FROM update_cohort")
    return cur.fetchone()[0]


def _pct(n: int | None, of: int) -> float | None:
    return round(100 * n / of, 1) if of and n is not None else None


def _silent(cur, day: dt.date) -> int:
    cur.execute("""SELECT count(*) FROM update_cohort c WHERE NOT EXISTS (
                       SELECT 1 FROM server_snapshots n WHERE n.server_id = c.server_id AND n.date = %s
                         AND n.answered_checks > 0)""", (day,))
    return cur.fetchone()[0]


def _players(cur, day: dt.date, today: dt.date, first_day: dt.date) -> dict | None:
    """Average players on days 1-3 after, and on the same weekdays a week earlier."""
    pairs = [(day + dt.timedelta(days=n), day + dt.timedelta(days=n - 7)) for n in (1, 2, 3)]
    pairs = [(a, b) for a, b in pairs if a < today and b > first_day]
    if not pairs:
        return None
    cur.execute("""SELECT d, avg(p)::float FROM (
                       SELECT (checked_at AT TIME ZONE 'UTC')::date AS d, checked_at, sum(players) AS p
                       FROM check_totals WHERE dim = 'all' GROUP BY checked_at) x
                   WHERE d = ANY(%s) GROUP BY d""", ([d for p in pairs for d in p],))
    avg = dict(cur.fetchall())
    pairs = [(a, b) for a, b in pairs if a in avg and b in avg]
    if not pairs:
        return None
    after, before = (sum(avg[p[i]] for p in pairs) / len(pairs) for i in (0, 1))
    return {"days": len(pairs), "after": round(after), "week_before": round(before),
            "change_pct": round(100 * (after / before - 1), 1) if before else None}


def _hours(cur, k: tuple, day: dt.date) -> dict | None:
    """From the checks: when the version showed up and how long until 50/80/90% of servers had it."""
    cur.execute("""SELECT checked_at, version, servers FROM version_checks
                   WHERE checked_at BETWEEN %s::date - 2 AND %s::date + 45 ORDER BY checked_at""", (day, day))
    checks: dict[dt.datetime, list] = defaultdict(list)
    for at, version, n in cur.fetchall():
        checks[at].append((version, n))
    start, out = None, {}
    for i, (at, rows) in enumerate(checks.items()):
        c = _merge(rows)
        total = sum(c.values())
        if start is None:
            if c.get(k, 0) < max(FIRST_MIN, FIRST_SHARE * total):
                continue
            if i == 0:
                return None                        # already there when the checks began
            start = at
        share = sum(n for x, n in c.items() if x >= k) / total if total else 0
        for goal in (50, 80, 90):
            if share >= goal / 100:
                out.setdefault(f"to_{goal}pct", round((at - start).total_seconds() / 3600, 1))
    return {"first_seen": start.isoformat(timespec="minutes"), **out} if start else None


def _mods(cur, start: dt.date, today: dt.date) -> dict | None:
    """Workshop updates of the mods in use after a game update (DayZ)."""
    cur.execute(f"""SELECT m, count(*) FROM (SELECT DISTINCT l.server_id, unnest(l.mod_ids) AS m
                                             FROM server_mod_lists l JOIN servers s ON s.id = l.server_id
                                             WHERE %s BETWEEN l.from_date AND l.to_date AND {_VISIBLE}) x
                    GROUP BY 1 HAVING count(*) >= %s""", (start - dt.timedelta(days=1), MOD_MIN))
    used = dict(cur.fetchall())
    if not used:
        return None
    cur.execute("""SELECT mod_id, (updated_at AT TIME ZONE 'UTC')::date FROM mod_updates
                   WHERE mod_id = ANY(%s) AND updated_at >= %s ORDER BY 2""",
                (list(used), start - dt.timedelta(days=7 * (MOD_WEEKS + 1))))
    when: dict[int, list[dt.date]] = defaultdict(list)
    for mod, day in cur.fetchall():
        when[mod].append(day)

    def first(mod: int, since: dt.date) -> int | None:      # days until its first update from that day on
        return next(((d - since).days for d in when[mod] if d >= since), None)

    def within(since: dt.date, n: int) -> float:
        return 100 * sum((x := first(m, since)) is not None and x <= n for m in used) / len(used)

    after = {m: first(m, start) for m in used}
    steps = [n for n in (0, 1, 3, 7) if start + dt.timedelta(days=n) < today]
    cur.execute("SELECT workshop_id, coalesce(title, name_on_servers) FROM mods WHERE workshop_id = ANY(%s)", (list(used),))
    names = dict(cur.fetchall())

    def rows(lo: int, hi: int) -> list[list]:
        hit = [m for m, n in after.items() if n is not None and lo <= n <= hi and start + dt.timedelta(days=n) < today]
        return [[str(m), names.get(m) or str(m), used[m], after[m]] for m in sorted(hit, key=lambda m: (-used[m], m))[:MOD_TOP]]
    weeks = [start - dt.timedelta(days=7 * k) for k in range(2, MOD_WEEKS + 2)]    # none reaches into the update
    return {"in_use": len(used), "updated_pct": {f"day{n}": round(within(start, n), 1) for n in steps},
            "usual_pct": {f"day{n}": round(sum(within(w, n) for w in weeks) / MOD_WEEKS, 1) for n in steps},
            "columns": ["id", "name", "servers", "days"], "quick": rows(0, 1), "later": rows(2, MOD_DAYS)}


def progress(cur, updates: list[dict]) -> dict | None:
    """The newest update check by check: [hours since it showed up, % of answering servers on it or newer]."""
    if not updates or not (updates[0].get("hours") or {}).get("first_seen"):
        return None
    start, k = dt.datetime.fromisoformat(updates[0]["hours"]["first_seen"]), key(updates[0]["version"])
    cur.execute("""SELECT checked_at, version, servers FROM version_checks WHERE checked_at BETWEEN %s AND %s ORDER BY 1""",
                (start, start + dt.timedelta(days=PROGRESS_DAYS)))
    checks: dict[dt.datetime, list] = defaultdict(list)
    for at, version, n in cur.fetchall():
        checks[at].append((version, n))
    points: list[list] = []
    for at, rows in checks.items():
        hours, c = (at - start).total_seconds() / 3600, _merge(rows)
        if (total := sum(c.values())) and (not points or hours - points[-1][0] >= PROGRESS_GAP - 0.1):
            points.append([round(hours, 1), round(100 * sum(n for x, n in c.items() if x >= k) / total, 1)])
    return {"version": updates[0]["version"], "from": start.isoformat(timespec="minutes"), "points": points}


def public(rep: dict | None, now: list | None = None, live: dict | None = None) -> dict | None:
    """What anybody may see of a game's report."""
    if not rep:
        return None
    return {"history_from": rep.get("history_from"), "computed": rep.get("computed"),
            "versions_now": now or [], "progress": live,
            "updates": [{k: v for k, v in u.items() if k not in PRIVATE} for u in rep.get("updates", [])]}


def report(conn, today: dt.date) -> dict:
    with conn.cursor() as cur:
        cur.execute(f"""SELECT n.date, n.version, count(*) FROM server_snapshots n JOIN servers s ON s.id = n.server_id
                        WHERE n.answered_checks > 0 AND n.date < %s AND {_VISIBLE}
                        GROUP BY 1, 2 ORDER BY 1""", (today,))
        by_day: dict[dt.date, list] = defaultdict(list)
        labels: dict[tuple, tuple[int, str]] = {}
        for day, version, n in cur.fetchall():
            by_day[day].append((version, n))
        cur.execute("""SELECT version, servers FROM version_checks
                       WHERE checked_at = (SELECT max(checked_at) FROM version_checks) AND checked_at >= %s""", (today,))
        if now_rows := cur.fetchall():
            by_day[today] = now_rows
        for rows in by_day.values():
            for version, n in rows:
                if (k := key(version)) and n > labels.get(k, (0, ""))[0]:
                    labels[k] = (n, version)
        days = [(d, _merge(r)) for d, r in sorted(by_day.items())]
        if not days:
            return {"updates": []}
        first_day, out = days[0][0], []
        for u in find(days):
            k, start = u["key"], u["start"]
            newer = [v for rows in by_day.values() for v, _ in rows if (x := key(v)) and x >= k]
            rep = {"version": labels[k][1], "replaced": labels[u["replaced"]][1], "start": start.isoformat()}
            out.append(rep)
            rep["hours"] = _hours(cur, k, start)
            if u["from_start"] or start - dt.timedelta(days=1) < first_day:
                rep["note"] = "started before our history"
                continue
            size = rep["active_servers"] = _cohort(cur, start)
            rep["steps"] = {}
            for n in STEPS:
                day = start + dt.timedelta(days=n)
                if day >= today:
                    break
                cur.execute("""SELECT count(*) FILTER (WHERE n.version = ANY(%s)), count(*)
                               FROM update_cohort c JOIN server_snapshots n ON n.server_id = c.server_id
                               WHERE n.date = %s AND n.answered_checks > 0""", (newer, day))
                new, answered = cur.fetchone()
                rep["steps"][f"day{n}"] = {"new": _pct(new, size), "older": _pct(answered - new, size),
                                           "silent": _pct(size - answered, size)}
            if "day1" in rep["steps"]:
                cur.execute("""SELECT c.host, count(*), count(n.server_id) FILTER (WHERE n.version = ANY(%s)), count(n.server_id)
                               FROM update_cohort c LEFT JOIN server_snapshots n
                                 ON n.server_id = c.server_id AND n.date = %s AND n.answered_checks > 0
                               GROUP BY 1 HAVING count(*) >= %s ORDER BY 2 DESC, 1 LIMIT 15""",
                            (newer, start + dt.timedelta(days=1), HOST_MIN))
                rep["hosts_day1"] = [[h, n, _pct(new, n), _pct(n - ans, n)] for h, n, new, ans in cur.fetchall()]
            before = start - dt.timedelta(days=7)
            if before - dt.timedelta(days=2) >= first_day:
                usual = _cohort(cur, before)
                for name, step in rep["steps"].items():
                    step["silent_usual"] = _pct(_silent(cur, before + dt.timedelta(days=int(name[3:]))), usual)
            rep["players"] = _players(cur, start, today, first_day)
            if config.IS_DAYZ and start - dt.timedelta(days=MOD_READY) >= first_day:    # by then most mod lists were read
                rep["mods"] = _mods(cur, start, today)
        cur.execute("DROP TABLE IF EXISTS update_cohort")
    return {"history_from": first_day.isoformat(), "host_columns": ["host", "servers", "new_pct", "silent_pct"],
            "updates": out[::-1]}


def _now(conn) -> list[list]:
    """The biggest versions at the latest check: [version, servers, with players, players]."""
    with conn.cursor() as cur:
        cur.execute("""SELECT version, servers, with_players, players FROM version_checks
                       WHERE checked_at = (SELECT max(checked_at) FROM version_checks)
                       ORDER BY servers DESC, version LIMIT 5""")
        return [list(r) for r in cur.fetchall()]


def run_and_log(conn, now: dt.datetime) -> dict | None:
    """After every regular check. Never fails the check."""
    try:
        record(conn, now)
        text = db.meta_get(conn, "updates_report")
        rep = json.loads(text) if text else None
        latest = _now(conn)
        lead = max((k for v, n, *_ in latest if (k := key(v)) and n >= REACH * sum(r[1] for r in latest)), default=None)
        if (not rep or rep["computed"] != now.date().isoformat() or rep["rules"] != VERSION
                or (lead and rep.get("lead") and list(lead) != rep["lead"])):
            t0 = time.monotonic()
            rep = {"computed": now.date().isoformat(), "rules": VERSION, "lead": list(lead) if lead else None,
                   **report(conn, now.date())}
            conn.commit()
            rep["seconds"] = round(time.monotonic() - t0, 1)
            db.meta_set(conn, "updates_report", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        with conn.cursor() as cur:
            db.meta_set(conn, "updates_live", json.dumps({"now": latest, "progress": progress(cur, rep["updates"])}))
        log.info("LAUNCHERDB_UPDATES %s", json.dumps({"now": latest, **rep}, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Game update report failed")
        return None
