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
With checks from before the update: hours until 50, 80 and 90% of all answering servers had it.

Worked out once a day and when a new update shows up; LAUNCHERDB_UPDATES after every regular check.
Owner only (GET /v1/{game}/admin/updates).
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

VERSION = "2"            # raise when the rules change: the report is worked out again
REACH = 0.10
FIRST_SHARE, FIRST_MIN = 0.05, 5
STEPS = (0, 1, 2, 3, 7)
HOST_MIN = 20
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
        log.info("LAUNCHERDB_UPDATES %s", json.dumps({"now": latest, **rep}, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Game update report failed")
        return None
