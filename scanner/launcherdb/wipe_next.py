"""Rust: when each server will probably wipe next (hub #14).

Rust servers report their last wipe to the second, and every wipe we have seen is kept in server_wipes. Where an
estimate comes from (servers.next_wipe_from), and whether players see it (SHOWN):

  history      shown. Its own rhythm: regular wipes that came the same time apart (weekly, every two weeks,
               twice a week, or any steady 2 to 10 days)
  forced_wipe  not shown. It has a rhythm, but the monthly forced wipe comes first: Facepunch's update makes every
               server wipe, on the first Thursday of the month at 19:00 UK time
  schedule     not shown. Too few wipes seen, but its tag says weekly or biweekly: the last wipe plus that
  latest       not shown. Nothing to go by: the forced wipe, which is only the latest it can be

On 28 Dec 2026 the first backtest had 91% of `history` within a day (83% within 2 hours), against 42% of
`schedule`; and 68% of servers with nothing to go by had wiped before the forced date. `forced_wipe` had only
3 to check, and all 3 had wiped earlier. They stay in the
backtest, so they can be shown once they are good enough.

No estimate (NULL) for a server that didn't wipe at the last forced wipe, or whose estimate has passed.
Estimates only: owners wipe when they like. backtest() holds the same rule against wipes that did happen
and is logged once a day as LAUNCHERDB_NEXTWIPE, so we know how far to trust each source.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
from collections import Counter, defaultdict

from . import db

log = logging.getLogger(__name__)

VERSION = "2"
SHOWN = ("history",)
DAY, HOUR = dt.timedelta(days=1), dt.timedelta(hours=1)
SLACK = 12 * HOUR                     # how far a regular wipe may stray from its rhythm
FORCED_FROM, FORCED_TO = 6 * HOUR, 30 * HOUR      # around the update: these wipes say nothing about the rhythm
LATE = 6 * HOUR                       # an estimate this long past was wrong
PERIODS = {"weekly": 7, "biweekly": 14}
_VISIBLE = "s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'"


def forced(year: int, month: int) -> dt.datetime:
    """The first Thursday of the month, 19:00 in the UK."""
    first = dt.date(year, month, 1)
    day = first + dt.timedelta(days=(3 - first.weekday()) % 7)
    summer = 4 <= month <= 10          # the UK's clocks change on the last Sundays of March and October
    return dt.datetime(day.year, day.month, day.day, 18 if summer else 19, tzinfo=dt.timezone.utc)


def next_forced(after: dt.datetime) -> dt.datetime:
    y, m = after.year, after.month
    while (f := forced(y, m)) <= after:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return f


def _is_forced(at: dt.datetime) -> bool:
    f = forced(at.year, at.month)
    return f - FORCED_FROM <= at <= f + FORCED_TO


def _near(gap: dt.timedelta, days: float) -> bool:
    return abs(gap - days * DAY) <= SLACK


def _rhythm(regular: list[dt.datetime]) -> tuple[dt.datetime, dt.timedelta] | None:
    """(next wipe, step) of a steady rhythm, from wipes that weren't forced (oldest first)."""
    gaps = [b - a for a, b in zip(regular, regular[1:])]
    for days in (7, 14):
        if gaps and all(_near(g, days) for g in gaps[-3:]):
            return regular[-1] + days * DAY, days * DAY
    if len(gaps) >= 3 and all(_near(a + b, 7) for a, b in zip(gaps[-3:], gaps[-2:])):
        return regular[-2] + 7 * DAY, 7 * DAY             # twice a week
    if len(gaps) >= 3:
        mid = statistics.median(g / DAY for g in gaps[-4:])
        if 2 <= mid <= 10 and all(_near(g, mid) for g in gaps[-4:]):
            return regular[-1] + mid * DAY, mid * DAY
    return None


def predict(wipes: list[dt.datetime], cycle: str | None, now: dt.datetime) -> tuple[dt.datetime, str] | None:
    """(when, source) for a server's known wipes, oldest first."""
    seen: list[dt.datetime] = []
    for w in sorted(w for w in wipes if w <= now):        # two within a day: the later one counts
        if seen and w - seen[-1] < DAY:
            seen.pop()
        seen.append(w)
    if not seen:
        return None
    last = seen[-1]
    force = next_forced(last + (DAY if _is_forced(last) else dt.timedelta(0)))
    if force <= now:                                      # it should have wiped by now
        return None
    regular = [w for w in seen if not _is_forced(w)]
    at, why = None, "history"
    if (r := _rhythm(regular)) is not None:
        at, step = r
    elif cycle in PERIODS:
        step = PERIODS[cycle] * DAY
        at, why = last + step, "schedule"
    if at is not None:
        while at < last + DAY:                            # a forced wipe came in between: same rhythm, next turn
            at += step
        if at <= now - LATE:
            at = None                                     # it skipped one: only the forced wipe is sure
        elif at <= now:
            return None
    if at is None or force <= at + SLACK:
        return force, "forced_wipe" if at is not None and why == "history" else "latest"
    return at, why


_WIPES = f"""
SELECT w.server_id, coalesce(w.wiped_at,
           -- before 25 Dec 2026 only the date was kept: an hour before the check that first showed it
           CASE WHEN s.first_seen < w.first_seen - interval '6 hours'
                 AND w.first_seen < (w.wipe_date + 1)::timestamp AT TIME ZONE 'UTC' + interval '3 hours'
                THEN w.first_seen - interval '1 hour' END) AS at
FROM server_wipes w JOIN servers s ON s.id = w.server_id
WHERE w.source = 'born' AND w.wipe_date > %(now)s::date - 100 AND {_VISIBLE}
UNION
SELECT s.id, s.wiped_at FROM servers s WHERE s.wiped_at IS NOT NULL AND s.last_seen > %(now)s::timestamptz - interval '2 days' AND {_VISIBLE}
"""


def _load(cur, now: dt.datetime) -> tuple[dict[int, list], dict[int, str | None], dict]:
    cur.execute(_WIPES, {"now": now})
    wipes = defaultdict(list)
    for sid, at in cur.fetchall():
        if at is not None:
            wipes[sid].append(at)
    cur.execute(f"""SELECT s.id, CASE WHEN 'weekly' = ANY(s.tags) THEN 'weekly' WHEN 'biweekly' = ANY(s.tags) THEN 'biweekly'
                                     WHEN 'monthly' = ANY(s.tags) THEN 'monthly' END, s.next_wipe_at, s.next_wipe_from, s.last_seen
                    FROM servers s WHERE {_VISIBLE} AND (s.last_seen > %s::timestamptz - interval '2 days' OR s.next_wipe_at IS NOT NULL)""", (now,))
    rows = cur.fetchall()
    return wipes, {r[0]: r[1] for r in rows if r[4] > now - 2 * DAY}, {r[0]: (r[2], r[3]) for r in rows}


def backtest(wipes: dict[int, list], cycles: dict[int, str | None], now: dt.datetime) -> dict:
    """The rule against what happened: for each server's last two wipes that had an earlier one to go by, the
    estimate made right after the earlier one. An estimate over a day past with no wipe is a miss."""
    out: dict[str, dict] = {}
    err, late, total = defaultdict(list), Counter(), Counter()     # by source, and by source and tag
    for sid, cycle in cycles.items():
        w = sorted(set(wipes.get(sid, ())))
        for i in range(max(0, len(w) - 3), len(w)):
            p = predict(w[:i + 1], cycle, w[i] + HOUR)
            if p is None:
                continue
            at, why = p
            keys = (why, f"{why}/{cycle or 'no tag'}")
            if i + 1 < len(w):
                if w[i + 1] - w[i] < DAY:                 # wiped again within a day: a restart of the same wipe
                    continue
                for k in keys:
                    total[k] += 1
                    err[k].append((w[i + 1] - at) / HOUR)
            elif at < now - DAY:
                for k in keys:
                    total[k] += 1
                    late[k] += 1
    for why, n in sorted(total.items()):
        e = err[why]
        out[why] = {"checked": n, "within_2h_pct": round(100 * sum(abs(x) <= 2 for x in e) / n),
                    "within_day_pct": round(100 * sum(abs(x) <= 24 for x in e) / n),
                    "earlier_pct": round(100 * sum(x < -24 for x in e) / n), "later_pct": round(100 * sum(x > 24 for x in e) / n),
                    "no_wipe_yet_pct": round(100 * late[why] / n)}
    return out


def run(conn, now: dt.datetime) -> dict | None:
    """After every regular check, before server_current is rebuilt. Never fails the check."""
    try:
        with conn.cursor() as cur:
            wipes, cycles, stored = _load(cur, now)
            new = {sid: predict(wipes[sid], cycles[sid], now) if sid in cycles and sid in wipes else None for sid in stored}
            changed = [(*(p or (None, None)), sid) for sid, p in new.items() if (p or (None, None)) != stored[sid]]
            cur.executemany("UPDATE servers SET next_wipe_at = %s, next_wipe_from = %s WHERE id = %s", changed)
        conn.commit()
        text = db.meta_get(conn, "next_wipe")
        rep = json.loads(text) if text else None
        if not rep or rep["version"] != VERSION or rep["day"] != now.date().isoformat():
            rep = {"day": now.date().isoformat(), "version": VERSION, "servers": len(cycles),
                   "estimates": dict(Counter(p[1] for p in new.values() if p)), "backtest": backtest(wipes, cycles, now)}
            db.meta_set(conn, "next_wipe", json.dumps(rep, separators=(",", ":")))
            log.info("LAUNCHERDB_NEXTWIPE %s", json.dumps(rep, separators=(",", ":")))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Next wipe estimates failed")
        return None
