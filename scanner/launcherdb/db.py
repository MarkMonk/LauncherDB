"""Database access (psycopg 3)."""
from __future__ import annotations

import datetime as dt
import logging
from importlib import resources

import psycopg
from psycopg.types.json import Jsonb  # noqa: F401  (used by phase 2)

from . import config

log = logging.getLogger(__name__)


def connect() -> psycopg.Connection:
    return psycopg.connect(config.DATABASE_URL, autocommit=False)


def init_schema(conn: psycopg.Connection) -> None:
    sql = resources.files("launcherdb").joinpath("schema.sql").read_text()
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()


def start_run(conn: psycopg.Connection, kind: str) -> int:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO scan_runs (kind) VALUES (%s) RETURNING id", (kind,))
        run_id = cur.fetchone()[0]
    conn.commit()
    return run_id


def finish_run(conn: psycopg.Connection, run_id: int, error: str | None = None, **counts) -> None:
    cols = ["finished_at = now()", "error = %(error)s"] + [f"{k} = %({k})s" for k in counts]
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE scan_runs SET {', '.join(cols)} WHERE id = %(id)s",
            {"id": run_id, "error": error, **counts},
        )
    conn.commit()


def upsert_server(cur, game: str, ip: str, query_port: int, game_port, steam_id, name, map_, version,
                  now: dt.datetime, answered: bool) -> int:
    cur.execute(
        """
        INSERT INTO servers (game, ip, query_port, game_port, steam_id, current_name, map, version,
                             first_seen, last_seen, last_answered)
        VALUES (%(game)s, %(ip)s, %(qp)s, %(gp)s, %(sid)s, %(name)s, %(map)s, %(ver)s,
                %(now)s, %(now)s, CASE WHEN %(ans)s THEN %(now)s::timestamptz END)
        ON CONFLICT (game, ip, query_port) DO UPDATE SET
            game_port     = COALESCE(EXCLUDED.game_port, servers.game_port),
            steam_id      = COALESCE(EXCLUDED.steam_id, servers.steam_id),
            current_name  = COALESCE(NULLIF(EXCLUDED.current_name, ''), servers.current_name),
            map           = COALESCE(NULLIF(EXCLUDED.map, ''), servers.map),
            version       = COALESCE(NULLIF(EXCLUDED.version, ''), servers.version),
            last_seen     = EXCLUDED.last_seen,
            last_answered = COALESCE(EXCLUDED.last_answered, servers.last_answered)
        RETURNING id
        """,
        {"game": game, "ip": ip, "qp": query_port, "gp": game_port, "sid": steam_id, "name": name,
         "map": map_, "ver": version, "now": now, "ans": answered},
    )
    server_id = cur.fetchone()[0]
    if name:
        cur.execute(
            """
            INSERT INTO server_names (server_id, name, first_seen, last_seen)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (server_id, name) DO UPDATE SET last_seen = EXCLUDED.last_seen
            """,
            (server_id, name, now, now),
        )
    return server_id


def record_check(cur, server_id: int, now: dt.datetime, steam_players, a2s_players, max_players,
                 online: bool, name, map_, version, perspective, password) -> None:
    cur.execute(
        """
        INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players, online)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        (server_id, now, steam_players, a2s_players, max_players, online),
    )
    # Count A2S players when the server answered, otherwise Steam's figure.
    players = a2s_players if a2s_players is not None else (steam_players or 0)
    cur.execute(
        """
        INSERT INTO server_snapshots (server_id, date, name, map, version, max_players, perspective,
                                      password, players_peak, players_sum, checks, answered_checks)
        VALUES (%(sid)s, %(date)s, %(name)s, %(map)s, %(ver)s, %(maxp)s, %(persp)s, %(pw)s,
                %(p)s, %(p)s, 1, %(ans)s)
        ON CONFLICT (server_id, date) DO UPDATE SET
            name            = COALESCE(EXCLUDED.name, server_snapshots.name),
            map             = COALESCE(EXCLUDED.map, server_snapshots.map),
            version         = COALESCE(EXCLUDED.version, server_snapshots.version),
            max_players     = COALESCE(EXCLUDED.max_players, server_snapshots.max_players),
            perspective     = COALESCE(EXCLUDED.perspective, server_snapshots.perspective),
            password        = COALESCE(EXCLUDED.password, server_snapshots.password),
            players_peak    = GREATEST(server_snapshots.players_peak, EXCLUDED.players_peak),
            players_sum     = server_snapshots.players_sum + EXCLUDED.players_sum,
            checks          = server_snapshots.checks + 1,
            answered_checks = server_snapshots.answered_checks + EXCLUDED.answered_checks
        """,
        {"sid": server_id, "date": now.date(), "name": name or None, "map": map_ or None,
         "ver": version or None, "maxp": max_players, "persp": perspective, "pw": password,
         "p": players, "ans": 1 if online else 0},
    )


def record_mods(cur, server_id: int, date: dt.date, mods: list[tuple[int, str]], source: str) -> None:
    for order, (wid, name) in enumerate(mods):
        cur.execute(
            """
            INSERT INTO mods (workshop_id, name_on_servers) VALUES (%s, %s)
            ON CONFLICT (workshop_id) DO UPDATE
              SET name_on_servers = COALESCE(NULLIF(EXCLUDED.name_on_servers, ''), mods.name_on_servers)
            """,
            (wid, name),
        )
        cur.execute(
            """
            INSERT INTO server_mods (server_id, mod_id, date, load_order, source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (server_id, mod_id, date) DO UPDATE
              SET load_order = EXCLUDED.load_order, source = EXCLUDED.source
            """,
            (server_id, wid, date, order, source),
        )


def mods_needing_details(conn: psycopg.Connection) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT workshop_id FROM mods
            WHERE details_fetched_at IS NULL
               OR details_fetched_at < now() - make_interval(hours => %s)
            """,
            (config.WORKSHOP_REFRESH_HOURS,),
        )
        return [r[0] for r in cur.fetchall()]


def save_workshop_items(conn: psycopg.Connection, items) -> None:
    def ts(v):
        return dt.datetime.fromtimestamp(v, dt.timezone.utc) if v else None

    with conn.cursor() as cur:
        for it in items:
            cur.execute(
                """
                INSERT INTO mods (workshop_id, title, author_steam_id, tags, file_size, created_at,
                                  updated_at, subscribers, lifetime_subscribers, favourites, views,
                                  status, details_fetched_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (workshop_id) DO UPDATE SET
                    title = COALESCE(EXCLUDED.title, mods.title),
                    author_steam_id = COALESCE(EXCLUDED.author_steam_id, mods.author_steam_id),
                    tags = COALESCE(EXCLUDED.tags, mods.tags),
                    file_size = COALESCE(EXCLUDED.file_size, mods.file_size),
                    created_at = COALESCE(EXCLUDED.created_at, mods.created_at),
                    updated_at = COALESCE(EXCLUDED.updated_at, mods.updated_at),
                    subscribers = COALESCE(EXCLUDED.subscribers, mods.subscribers),
                    lifetime_subscribers = COALESCE(EXCLUDED.lifetime_subscribers, mods.lifetime_subscribers),
                    favourites = COALESCE(EXCLUDED.favourites, mods.favourites),
                    views = COALESCE(EXCLUDED.views, mods.views),
                    status = EXCLUDED.status,
                    details_fetched_at = now()
                """,
                (it.workshop_id, it.title, it.author_steam_id, it.tags, it.file_size,
                 ts(it.created_at), ts(it.updated_at), it.subscribers, it.lifetime_subscribers,
                 it.favourites, it.views, it.status),
            )
            if it.requires is not None:
                cur.execute("DELETE FROM mod_dependencies WHERE mod_id = %s", (it.workshop_id,))
                for req in it.requires:
                    cur.execute(
                        "INSERT INTO mod_dependencies (mod_id, requires_mod_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (it.workshop_id, req),
                    )
    conn.commit()


def save_daily_stats(conn: psycopg.Connection, date: dt.date, **values) -> None:
    cols = list(values)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO daily_stats (date, {', '.join(cols)}, updated_at)
            VALUES (%(date)s, {', '.join(f'%({c})s' for c in cols)}, now())
            ON CONFLICT (date) DO UPDATE SET
              {', '.join(f'{c} = COALESCE(EXCLUDED.{c}, daily_stats.{c})' for c in cols)},
              updated_at = now()
            """,
            {"date": date, **values},
        )
    conn.commit()


def roll_up_old_checks(conn: psycopg.Connection, days: int = 90) -> int:
    """Delete per-check rows older than `days`; the daily snapshots keep the summary."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks WHERE checked_at < now() - make_interval(days => %s)", (days,))
        n = cur.rowcount
    conn.commit()
    return n
