"""Wipe results: what a wipe does for a server's players, by day, time and how often it wipes.

Where the time of a wipe comes from (server_wipes.wiped_at, kept for every wipe from 25 Dec 2026):
  Rust              the `born` tag, exact. For older wipes only the latest was kept to the minute;
                    the others are timed by the first check that showed them (2 hours apart)
  Project Zomboid   lastWipe in the settings, exact, read once a day
  7 Days to Die,    the in-game day falling back to the start between two checks (detect(), source
  ARK               'reset', from 25 Dec 2026). A new customer on a rented address looks the same
DayZ and SCUM servers only put a date in their name, if anything: no time, so they are left out.

wipe_results, one row per timed wipe: average players in the 72 hours before, on day 1, 2, 3 and 7
after, and the first day's peak. `_share` columns are the server's players per million of all the
players we count in that game at the same checks, so weekends, holidays and the evening rush don't
pass for an effect of the wipe. A day counts once it is over and only if the server didn't wipe
again before its end; the 72 hours before must be free of wipes too.

In the report each owner counts once per group (the median of their wipes), so a network that wipes 30
servers on Mondays can't decide what Mondays look like. Owner = same website, else same Discord, else the
same distinctive word in the name. It still compares groups of different servers, so "Thursday wipes do better" can also mean that
better servers wipe on Thursdays. Owner only (GET /v1/{game}/admin/wipes, and per server).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
import time
from collections import defaultdict
from urllib.parse import urlparse

from . import config, db

log = logging.getLogger(__name__)

VERSION = "2"            # raise when the rules change: every result is worked out again
RECOUNT_DAYS = 9         # a wipe's row is final once its day 7 is over
MIN_BEFORE, MIN_DAY = 12, 6      # checks needed in the 72 hours before / in a day
MIN_PLAYERS = 5          # average before or on day 1, for a wipe to count in the report
MIN_GROUP = 20           # owners
MIN_VALUES = 10          # owners behind any single figure
CAP = 20.0               # a server going from none to many counts as 20x
DAY_MAX, DAY_FROM = 30, 4        # a reset lands on day 30 or lower, from day 4 or higher, at most half
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
CADENCES = ("weekly", "biweekly", "monthly")

_VISIBLE = "s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'"


def detect(conn, now: dt.datetime) -> int:
    """7 Days to Die, ARK: servers whose in-game day fell back since the last check that showed it."""
    if not (config.IS_SDTD or config.IS_ASA):
        return 0
    field = "list_info" if config.IS_SDTD else "settings"
    with conn.cursor() as cur:
        cur.execute(f"""CREATE TEMP TABLE days_now ON COMMIT DROP AS
                        SELECT id AS server_id, ({field}->>'day')::int AS day FROM servers
                        WHERE last_seen = %s AND {field}->>'day' ~ '^[0-9]{{1,8}}$'""", (now,))
        cur.execute("""
            INSERT INTO server_wipes (server_id, wipe_date, source, first_seen, last_seen, wiped_at)
            SELECT x.server_id, (x.at AT TIME ZONE 'UTC')::date, 'reset', %(now)s, %(now)s, x.at FROM (
                SELECT n.server_id, coalesce((SELECT max(c.checked_at) FROM player_checks c
                                              WHERE c.server_id = n.server_id AND c.checked_at < %(now)s AND c.online),
                                             o.changed_at) AS last_at
                FROM days_now n JOIN server_days o ON o.server_id = n.server_id
                WHERE o.day >= %(from)s AND n.day <= o.day / 2 AND n.day <= %(max)s) p
            -- half way between the two checks; away for over a day = no idea when, so not timed
            CROSS JOIN LATERAL (SELECT p.server_id, p.last_at + (%(now)s - p.last_at) / 2 AS at) x
            WHERE %(now)s - p.last_at < interval '1 day'
            ON CONFLICT (server_id, wipe_date) DO NOTHING""", {"now": now, "from": DAY_FROM, "max": DAY_MAX})
        found = cur.rowcount
        cur.execute("""INSERT INTO server_days (server_id, day, changed_at) SELECT server_id, day, %s FROM days_now
                       ON CONFLICT (server_id) DO UPDATE SET day = EXCLUDED.day, changed_at = EXCLUDED.changed_at
                       WHERE server_days.day <> EXCLUDED.day""", (now,))
        cur.execute("DROP TABLE days_now")
    conn.commit()
    return found


_EVENTS = f"""
CREATE TEMP TABLE wipe_events ON COMMIT DROP AS
SELECT * FROM (
    SELECT server_id, at, how, lag(any_at) OVER w AS prev, lead(any_at) OVER w AS next FROM (
        SELECT x.*, coalesce(x.at, x.wipe_date + interval '12 hours') AS any_at FROM (
            SELECT w.server_id, w.wipe_date::timestamp AT TIME ZONE 'UTC' AS wipe_date,
                   CASE WHEN w.wiped_at IS NOT NULL THEN w.wiped_at
                        -- Rust, older wipes: an hour before the check that first showed it
                        WHEN %(rust)s AND s.first_seen < w.first_seen - interval '6 hours'
                             AND w.first_seen < (w.wipe_date + 1)::timestamp AT TIME ZONE 'UTC' + interval '3 hours'
                             THEN w.first_seen - interval '1 hour' END AS at,
                   CASE WHEN w.wiped_at IS NOT NULL AND w.source = 'born' THEN 'exact' ELSE 'check' END AS how
            FROM server_wipes w JOIN servers s ON s.id = w.server_id
            WHERE w.source IN ('born', 'reset') AND {_VISIBLE}) x) y
    WINDOW w AS (PARTITION BY server_id ORDER BY any_at)) z
WHERE at <= %(now)s AND at > %(since)s
"""

_AVG = "avg({v}) FILTER (WHERE x.checked_at >= e.at + interval '{a} hours' AND x.checked_at < e.at + interval '{b} hours')"
_DAY = ("CASE WHEN e.at + interval '{b} hours' <= %(now)s AND (e.next IS NULL OR e.next >= e.at + interval '{b} hours') "
        "AND count(*) FILTER (WHERE x.checked_at >= e.at + interval '{a} hours' "
        "AND x.checked_at < e.at + interval '{b} hours') >= %(min_day)s THEN {what} END")


def _day(a: int, b: int) -> str:
    return ", ".join(_DAY.format(a=a, b=b, what=_AVG.format(v=v, a=a, b=b)) for v in ("x.players", "x.share"))


_PEAK = _DAY.format(a=0, b=24, what="max(x.players) FILTER (WHERE x.checked_at >= e.at AND x.checked_at < e.at + interval '24 hours')")
_BEFORE = ("CASE WHEN (e.prev IS NULL OR e.prev <= e.at - interval '72 hours') "
           "AND count(*) FILTER (WHERE x.checked_at < e.at) >= %(min_before)s "
           "THEN avg({v}) FILTER (WHERE x.checked_at < e.at) END")
_RESULTS = f"""
INSERT INTO wipe_results (server_id, wiped_at, how, days_since_last, before_avg, before_share, day1_peak,
                          day1_avg, day1_share, day2_avg, day2_share, day3_avg, day3_share, day7_avg, day7_share)
SELECT e.server_id, e.at, e.how, round((extract(epoch FROM e.at - e.prev) / 86400)::numeric, 1),
       {_BEFORE.format(v="x.players")}, {_BEFORE.format(v="x.share")}, {_PEAK},
       {_day(0, 24)}, {_day(24, 48)}, {_day(48, 72)}, {_day(144, 168)}
FROM wipe_events e
JOIN LATERAL (
    SELECT c.checked_at, p.n AS players, p.n * 1e6 / t.players AS share
    FROM player_checks c JOIN wipe_totals t ON t.checked_at = c.checked_at
    CROSS JOIN LATERAL (SELECT LEAST(CASE WHEN c.list_verdict = 'confirmed' THEN c.a2s_players
        ELSE LEAST(coalesce(c.a2s_players, c.steam_players), coalesce(c.steam_players, c.a2s_players)) END, 10000)::float AS n) p
    WHERE c.server_id = e.server_id AND c.online AND p.n IS NOT NULL
      AND c.checked_at >= e.at - interval '72 hours' AND c.checked_at < e.at + interval '168 hours') x ON true
GROUP BY e.server_id, e.at, e.how, e.prev, e.next
ON CONFLICT DO NOTHING
"""


def count(conn, now: dt.datetime, everything: bool = False) -> int:
    """Work out the results of recent wipes (or all of them) again. Returns rows written."""
    since = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc) if everything else now - dt.timedelta(days=RECOUNT_DAYS)
    with conn.cursor() as cur:
        cur.execute("""UPDATE server_wipes w SET wiped_at = s.wiped_at FROM servers s
                       WHERE s.id = w.server_id AND w.wiped_at IS NULL AND w.source = 'born'
                         AND (s.wiped_at AT TIME ZONE 'UTC')::date = w.wipe_date""")
        cur.execute("""CREATE TEMP TABLE wipe_totals ON COMMIT DROP AS
                       SELECT checked_at, sum(players)::float AS players FROM check_totals WHERE dim = 'all'
                       GROUP BY 1 HAVING sum(players) > 0""")
        cur.execute("SELECT min(checked_at) FROM player_checks")
        start = cur.fetchone()[0]
        cur.execute(_EVENTS, {"now": now, "since": max(since, start) if start else since, "rust": config.IS_RUST})
        cur.execute("ANALYZE wipe_events; ANALYZE wipe_totals")
        cur.execute("DELETE FROM wipe_results WHERE wiped_at > %s", (since,))
        cur.execute(_RESULTS, {"now": now, "min_day": MIN_DAY, "min_before": MIN_BEFORE})
        n = cur.rowcount
        cur.execute("DROP TABLE wipe_events; DROP TABLE wipe_totals")
    conn.commit()
    return n


def _ratio(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or (a == 0 and b == 0):
        return None
    return CAP if b <= 0 else min(CAP, a / b)


COLUMNS = ("group", "owners", "wipes", "players_before", "players_day1", "times_players", "times_share", "doubled_pct",
           "fell_pct", "day3_of_day1", "day7_of_day1")


SHARED_SITES = ("battlemetrics.com", "steamcommunity.com", "youtube.com", "twitch.tv", "facebook.com", "discord.com",
                "rustmaps.com", "x.com", "twitter.com", "tiktok.com", "instagram.com", "google.com", "linktr.ee")


def owner(server_id: int, name: str | None, discord: str | None, website: str | None) -> str:
    from .mod_report import brand_of
    host = (urlparse(website).hostname or "").lower().removeprefix("www.") if website else ""
    if host and not host.endswith(SHARED_SITES):
        return host
    if discord:
        return discord.lower()
    return f"name:{b}" if (b := brand_of(name)) else f"id:{server_id}"


def _measures(r: dict) -> tuple:
    return (r["before_avg"], r["day1_avg"], _ratio(r["day1_avg"], r["before_avg"]),
            _ratio(r["day1_share"], r["before_share"]), _ratio(r["day3_share"], r["day1_share"]),
            _ratio(r["day7_share"], r["day1_share"]))


def _line(name: str, rows: list[dict]) -> list:
    """Medians for one group, each owner counted once. times_share: day 1 against the days before, by
    share of the game's players."""
    by_owner = defaultdict(list)
    for r in rows:
        by_owner[r["owner"]].append(_measures(r))
    cols = []
    for k in range(6):
        per = [statistics.median(v) for m in by_owner.values() if (v := [x[k] for x in m if x[k] is not None])]
        cols.append(per if len(per) >= MIN_VALUES else [])
    before, day1, times, share, d3, d7 = ([round(statistics.median(c), 2)] if c else [None] for c in cols)
    s = cols[3]
    return [name, len(by_owner), len(rows), *before, *day1, *times, *share,
            round(100 * sum(x >= 2 for x in s) / len(s)) if s else None,
            round(100 * sum(x < 1 for x in s) / len(s)) if s else None, *d3, *d7]


def _gap(days: float | None) -> str:
    return ("not known" if days is None else "3-5 days" if days < 5.5 else "6-8 days" if days < 8.5
            else "9-16 days" if days < 16.5 else "17+ days")


def report(conn) -> dict:
    from .gamehub import region
    with conn.cursor() as cur:
        cur.execute(f"""SELECT r.*, s.tags, s.current_name, s.discord, i.country, d.website
                        FROM wipe_results r JOIN servers s ON s.id = r.server_id
                        LEFT JOIN ip_info i ON i.ip = s.ip LEFT JOIN rust_details d ON d.server_id = s.id
                        WHERE {_VISIBLE}""")
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute("SELECT source, count(*), count(wiped_at) FROM server_wipes GROUP BY 1 ORDER BY 1")
        known = {s: [n, timed] for s, n, timed in cur.fetchall()}
    used = [r for r in rows if r["before_avg"] is not None and r["day1_avg"] is not None
            and max(r["before_avg"], r["day1_avg"]) >= MIN_PLAYERS]
    groups: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for r in used:
        r["owner"] = owner(r["server_id"], r["current_name"], r["discord"], r["website"])
        at = r["wiped_at"].astimezone(dt.timezone.utc)
        day = DAYS[at.weekday()]
        cadence = next((c for c in CADENCES if c in (r["tags"] or [])), "not stated")
        zone = region(r["country"], None) if r["country"] else None
        zone = "us" if zone in ("us-east", "us-west") else zone if zone in ("eu", None) else "other"
        b = r["before_avg"]
        groups["weekday"][day].append(r)
        groups["cadence"][cadence].append(r)
        groups["cadence_weekday"][f"{cadence} {day}"].append(r)
        groups["since_last"][_gap(r["days_since_last"])].append(r)
        groups["size"]["under 10" if b < 10 else "10-50" if b < 50 else "50+"].append(r)
        if zone:
            h = at.hour // 4 * 4
            groups["region_hour_utc"][f"{zone} {h:02d}-{h + 4:02d}"].append(r)
    first = min((r["wiped_at"] for r in rows), default=None)
    return {
        "from": first.date().isoformat() if first else None, "known": known, "timed": len(rows), "used": len(used),
        "exact": sum(r["how"] == "exact" for r in used), "columns": COLUMNS, "all": _line("all", used),
        **{g: [_line(k, v) for k, v in sorted(d.items(), key=lambda x: (DAYS.index(x[0]) if x[0] in DAYS else 9, x[0]))
               if len({r["owner"] for r in v}) >= MIN_GROUP] for g, d in groups.items()},
    }


def run_and_log(conn, now: dt.datetime) -> dict | None:
    """After every regular check; the results are worked out at the day's first. Never fails the check."""
    try:
        found = detect(conn, now)
        text = db.meta_get(conn, "wipes_report")
        rep = json.loads(text) if text else None
        today = now.date().isoformat()
        if not rep or rep["computed"] != today or rep["rules"] != VERSION:
            t0 = time.monotonic()
            count(conn, now, everything=not rep or rep["rules"] != VERSION)
            rep = {"computed": today, "rules": VERSION, **report(conn)}
            conn.commit()
            rep["seconds"] = round(time.monotonic() - t0, 1)
            db.meta_set(conn, "wipes_report", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        log.info("LAUNCHERDB_WIPES %s", json.dumps({"resets_now": found, **rep}, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Wipe results failed")
        return None
