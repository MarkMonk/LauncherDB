"""Daily mod usage for games other than DayZ that report mod lists (ARK, Project Zomboid).

DayZ has the full mod report (mod_report.py, Workshop details and network-aware lifts). ARK
and Zomboid servers report mod lists too, but without Workshop details: ARK gives CurseForge
project IDs (names need CurseForge's API, not used yet), Zomboid gives internal mod names
(stored as mods.name_on_servers, keyed by pz.mod_key). So this report sticks to what our own
history shows:

- how many servers run mods, and how many different mods are in use;
- the most-used mods: servers running each today, busy servers among them (7-day average of
  10+ players), and players on those servers at the latest check;
- movers: servers now against 7 days ago (only once there are 7 days of history), and
  servers that added or dropped each mod over the last 7 days.

Runs once a day after a check (scan.after_check). A short summary is logged as
LAUNCHERDB_MODUSAGE_<GAME>; the full report is kept in meta 'mod_usage' and owners read it at
GET /v1/{game}/admin/mod-usage.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from . import config, db

log = logging.getLogger(__name__)

VERSION = 1
BUSY_AVG = 10        # 7-day average players for a "busy" server
TOP = 25


def _rows(cur, sql: str, params: dict) -> list[dict]:
    cur.execute(sql, params)
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def report(conn, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute("SELECT max(to_date), min(from_date) FROM server_mod_lists WHERE mod_ids <> '{}'")
        today, first = cur.fetchone()
        if today is None:
            return {"game": config.GAME, "generated_at": now.isoformat(), "note": "no mod lists recorded yet"}
        week_ago = today - dt.timedelta(days=7)
        p = {"today": today, "week_ago": week_ago, "since": now - dt.timedelta(days=7), "busy": BUSY_AVG,
             "top": TOP}
        cur.execute("""
            CREATE TEMP TABLE _mu_busy ON COMMIT DROP AS
            SELECT server_id FROM player_checks WHERE checked_at > %(since)s AND online
            GROUP BY server_id HAVING avg(coalesce(a2s_players, steam_players, 0)) >= %(busy)s""", p)
        cur.execute("""
            CREATE TEMP TABLE _mu_today ON COMMIT DROP AS
            SELECT sm.server_id, sm.mod_id FROM server_mods_on(%(today)s::date) sm""", p)
        cur.execute("""SELECT count(*) FILTER (WHERE mods_checked_at > %(since)s),
                              count(*) FILTER (WHERE mods_checked_at > %(since)s AND cardinality(mod_ids) > 0)
                       FROM servers""", p)
        checked, modded = cur.fetchone()
        cur.execute("SELECT count(DISTINCT mod_id), count(DISTINCT server_id) FROM _mu_today")
        mods_in_use, servers_with_mods_today = cur.fetchone()
        top = _rows(cur, """
            SELECT t.mod_id AS id, m.name_on_servers AS name, count(*) AS servers,
                   count(b.server_id) AS busy_servers, coalesce(sum(c.players), 0) AS players
            FROM _mu_today t JOIN mods m ON m.workshop_id = t.mod_id
            LEFT JOIN _mu_busy b ON b.server_id = t.server_id
            LEFT JOIN server_current c ON c.server_id = t.server_id
            GROUP BY t.mod_id, m.name_on_servers ORDER BY servers DESC, players DESC LIMIT %(top)s""", p)
        top_busy = _rows(cur, """
            SELECT t.mod_id AS id, m.name_on_servers AS name, count(*) AS busy_servers
            FROM _mu_today t JOIN _mu_busy b ON b.server_id = t.server_id JOIN mods m ON m.workshop_id = t.mod_id
            GROUP BY t.mod_id, m.name_on_servers ORDER BY busy_servers DESC LIMIT %(top)s""", p)
        movers = None
        if first <= week_ago:
            movers = _rows(cur, """
                WITH now_ AS (SELECT mod_id, count(*) AS n FROM _mu_today GROUP BY mod_id),
                     then_ AS (SELECT mod_id, count(*) AS n FROM server_mods_on(%(week_ago)s::date) GROUP BY mod_id)
                SELECT coalesce(a.mod_id, b.mod_id) AS id, m.name_on_servers AS name,
                       coalesce(a.n, 0) AS servers_now, coalesce(b.n, 0) AS servers_7d_ago,
                       coalesce(a.n, 0) - coalesce(b.n, 0) AS change
                FROM now_ a FULL JOIN then_ b ON a.mod_id = b.mod_id
                JOIN mods m ON m.workshop_id = coalesce(a.mod_id, b.mod_id)
                ORDER BY abs(coalesce(a.n, 0) - coalesce(b.n, 0)) DESC LIMIT %(top)s""", p)
        # adds / drops: a server's first and last day with each mod inside the last 7 days,
        # counting only servers whose lists we also had before / after
        changes = _rows(cur, """
            WITH lists AS (
                SELECT server_id, mod_ids, GREATEST(from_date, %(today)s::date - 29) AS first_day, to_date AS last_day
                FROM server_mod_lists WHERE to_date > %(today)s::date - 30 AND mod_ids <> '{}'),
            spans AS (
                SELECT server_id, mod_id, min(first_day) AS first_day, max(last_day) AS last_day
                FROM lists, unnest(mod_ids) AS mod_id GROUP BY server_id, mod_id),
            server_days AS (
                SELECT server_id, min(first_day) AS first_day, max(last_day) AS last_day
                FROM lists GROUP BY server_id)
            SELECT s.mod_id AS id, m.name_on_servers AS name,
                   count(*) FILTER (WHERE s.first_day > %(week_ago)s AND d.first_day < s.first_day) AS added_7d,
                   count(*) FILTER (WHERE s.last_day < %(today)s AND s.last_day >= %(week_ago)s
                                    AND d.last_day > s.last_day) AS dropped_7d
            FROM spans s JOIN server_days d ON d.server_id = s.server_id JOIN mods m ON m.workshop_id = s.mod_id
            GROUP BY s.mod_id, m.name_on_servers
            HAVING count(*) FILTER (WHERE s.first_day > %(week_ago)s AND d.first_day < s.first_day) > 0
                OR count(*) FILTER (WHERE s.last_day < %(today)s AND s.last_day >= %(week_ago)s
                                    AND d.last_day > s.last_day) > 0
            ORDER BY 3 DESC, 4 DESC LIMIT %(top)s""", p)
        cur.execute("SELECT count(*) FROM _mu_busy")
        busy = cur.fetchone()[0]
    conn.commit()
    return {
        "game": config.GAME, "generated_at": now.isoformat(), "date": today.isoformat(),
        "history_since": first.isoformat(), "id_kind": {"asa": "CurseForge project ID", "pz": "hash of internal name"}
        .get(config.GAME, "Workshop ID"),
        "servers_with_mod_lists_7d": checked, "modded_servers_7d": modded, "servers_with_mods_today": servers_with_mods_today,
        "mods_in_use_today": mods_in_use, "busy_servers": busy,
        "top_by_servers": top, "top_on_busy_servers": top_busy, "movers_7d": movers, "adds_drops_7d": changes,
    }


def summary(rep: dict) -> dict:
    """A short version for the log line."""
    def short(rows, keys, n=8):
        return [[r.get(k) for k in keys] for r in (rows or [])[:n]]
    return {k: rep.get(k) for k in ("game", "date", "history_since", "modded_servers_7d",
                                       "servers_with_mods_today", "mods_in_use_today", "busy_servers")} | {
        "top": short(rep.get("top_by_servers"), ("id", "name", "servers", "busy_servers", "players")),
        "top_busy": short(rep.get("top_on_busy_servers"), ("id", "name", "busy_servers")),
        "adds_drops": short(rep.get("adds_drops_7d"), ("id", "name", "added_7d", "dropped_7d"), 5),
        "movers": short(rep.get("movers_7d"), ("id", "name", "change"), 5) if rep.get("movers_7d") else None,
    }


def due(conn, now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    if db.meta_get(conn, "mod_usage_version") != str(VERSION):
        return True
    last = db.meta_get(conn, "mod_usage_at")
    return not last or dt.datetime.fromisoformat(last) < now - dt.timedelta(hours=23)


def run_and_log(conn, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    rep = report(conn, now)
    db.meta_set(conn, "mod_usage", json.dumps(rep, separators=(",", ":"), default=str))
    db.meta_set(conn, "mod_usage_at", now.isoformat())
    db.meta_set(conn, "mod_usage_version", str(VERSION))
    conn.commit()
    log.info("LAUNCHERDB_MODUSAGE_%s %s", config.GAME.upper(),
             json.dumps(summary(rep), separators=(",", ":"), default=str))
    return rep


def latest(conn) -> dict | None:
    text = db.meta_get(conn, "mod_usage")
    return json.loads(text) if text else None
