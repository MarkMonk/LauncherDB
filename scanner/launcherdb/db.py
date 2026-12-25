"""Database access (psycopg 3)."""
from __future__ import annotations

import datetime as dt
import logging
from importlib import resources

import psycopg
from psycopg.types.json import Jsonb  # noqa: F401  (used by phase 2)

from . import config

from .redact import redact  # noqa: E402

log = logging.getLogger(__name__)


def connect() -> psycopg.Connection:
    """A connection whose unqualified table names are this game's tables (config.DB_SCHEMA)."""
    if config.DB_SCHEMA == "public":
        return psycopg.connect(config.DATABASE_URL, autocommit=False)
    return psycopg.connect(config.DATABASE_URL, autocommit=False,
                           options=f"-c search_path={config.DB_SCHEMA}")


def init_schema(conn: psycopg.Connection) -> None:
    sql = resources.files("launcherdb").joinpath("schema.sql").read_text()
    with conn.cursor() as cur:
        if config.DB_SCHEMA != "public":
            cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{config.DB_SCHEMA}"')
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
            {"id": run_id, "error": redact(error), **counts},
        )
    conn.commit()


def upsert_server(cur, game: str, ip: str, query_port: int, game_port, steam_id, name, map_, version,
                  now: dt.datetime, answered: bool, map_name=None, is_official=None, tags=None,
                  name_info=None, wiped_at=None, settings=None, keep_discord=False) -> int:
    """`name_info` is a names.NameInfo parsed from the current name (Discord invite, wipe).
    `wiped_at`: the exact last wipe, where the server reports it (Rust's born tag)."""
    ni = name_info
    cur.execute(
        """
        INSERT INTO servers (game, ip, query_port, game_port, steam_id, current_name, map, version,
                             first_seen, last_seen, last_answered, map_name, is_official, tags,
                             discord, wipe_date, fresh_wipe_since, wiped_at, settings, settings_at)
        VALUES (%(game)s, %(ip)s, %(qp)s, %(gp)s, %(sid)s, %(name)s, %(map)s, %(ver)s,
                %(now)s, %(now)s, CASE WHEN %(ans)s THEN %(now)s::timestamptz END,
                %(map_name)s, %(official)s, %(tags)s,
                %(discord)s, %(wipe)s, CASE WHEN %(fresh)s THEN %(now)s::date END, %(wiped_at)s,
                %(settings)s, CASE WHEN %(settings)s::jsonb IS NOT NULL THEN %(now)s END)
        ON CONFLICT (game, ip, query_port) DO UPDATE SET
            game_port     = COALESCE(EXCLUDED.game_port, servers.game_port),
            steam_id      = COALESCE(EXCLUDED.steam_id, servers.steam_id),
            current_name  = COALESCE(NULLIF(EXCLUDED.current_name, ''), servers.current_name),
            map           = COALESCE(NULLIF(EXCLUDED.map, ''), servers.map),
            version       = COALESCE(NULLIF(EXCLUDED.version, ''), servers.version),
            last_seen     = EXCLUDED.last_seen,
            last_answered = COALESCE(EXCLUDED.last_answered, servers.last_answered),
            excluded      = CASE WHEN servers.excluded = 'farm_listing' THEN NULL ELSE servers.excluded END,
            map_name      = COALESCE(EXCLUDED.map_name, servers.map_name),
            is_official   = COALESCE(EXCLUDED.is_official, servers.is_official),
            tags          = COALESCE(EXCLUDED.tags, servers.tags),
            -- a link from the description stays until the settings are read again (once a day)
            discord       = CASE WHEN EXCLUDED.discord IS NOT NULL THEN EXCLUDED.discord
                                 WHEN %(has_name)s AND NOT %(keep_discord)s
                                      AND (servers.settings IS NULL OR EXCLUDED.settings IS NOT NULL)
                                 THEN NULL ELSE servers.discord END,
            wipe_date     = CASE WHEN EXCLUDED.wipe_date IS NULL THEN servers.wipe_date
                                 ELSE GREATEST(EXCLUDED.wipe_date, servers.wipe_date) END,
            fresh_wipe_since = CASE WHEN NOT %(has_name)s THEN servers.fresh_wipe_since
                                    WHEN %(fresh)s THEN COALESCE(servers.fresh_wipe_since, EXCLUDED.fresh_wipe_since)
                                    END,
            wiped_at      = COALESCE(EXCLUDED.wiped_at, servers.wiped_at),
            settings      = COALESCE(EXCLUDED.settings, servers.settings),
            settings_at   = COALESCE(EXCLUDED.settings_at, servers.settings_at)
        RETURNING id, fresh_wipe_since
        """,
        {"game": game, "ip": ip, "qp": query_port, "gp": game_port, "sid": steam_id, "name": name,
         "map": map_, "ver": version, "now": now, "ans": answered,
         "map_name": map_name, "official": is_official, "tags": tags or None,
         "has_name": bool(name) and ni is not None, "keep_discord": keep_discord,
         "discord": ni.discord if ni else None, "wipe": ni.wipe_date if ni else None,
         "fresh": bool(ni and ni.fresh_claim), "wiped_at": wiped_at,
         "settings": Jsonb(settings) if settings else None},
    )
    server_id, fresh_since = cur.fetchone()
    wipe = ((ni.wipe_date, ni.wipe_source) if ni and ni.wipe_date
            else (fresh_since, "claim") if fresh_since else None)
    if wipe:
        cur.execute(
            """
            INSERT INTO server_wipes (server_id, wipe_date, source, first_seen, last_seen, wiped_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (server_id, wipe_date) DO UPDATE SET last_seen = EXCLUDED.last_seen,
                source = CASE WHEN EXCLUDED.source = 'born' THEN 'born' ELSE server_wipes.source END,
                wiped_at = COALESCE(EXCLUDED.wiped_at, server_wipes.wiped_at)
            """,
            (server_id, wipe[0], wipe[1], now, now, wiped_at if wipe[1] == "born" else None),
        )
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
                 online: bool, name, map_, version, perspective, password, tags=None,
                 map_name=None, plist=None, list_verdict=None, rtt_ms=None) -> None:
    """`tags` is a dayz_tags.DayZTags (or None when the server published none); `plist` a
    playerlist.ListSummary when the player list was asked for."""
    from . import playerlist
    t = tags
    counts = [x for x in (a2s_players, steam_players) if x is not None]
    if counts and min(counts) > 0:
        cur.execute("UPDATE servers SET last_populated = %s WHERE id = %s", (now, server_id))
    cur.execute(
        """
        INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players, online,
                                   queue, game_time, list_count, list_named, list_zero_time,
                                   list_same_time, list_verdict, rtt_ms, list_longest, list_first_group,
                                   list_median)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        (server_id, now, steam_players, a2s_players, max_players, online,
         t.queue if t else None, t.game_time if t else None,
         plist.count if plist else None, plist.named if plist else None,
         plist.zero_time if plist else None, plist.same_time if plist else None, list_verdict,
         rtt_ms, plist.longest if plist else None, plist.first_group if plist else None,
         plist.median if plist and config.IS_RUST else None),
    )
    # Honest count: the server's own figure if its player list confirms it, otherwise the
    # lower of its own figure and Steam's (either can be inflated).
    players = playerlist.honest_count(a2s_players, steam_players, list_verdict)
    cur.execute(
        """
        INSERT INTO server_snapshots (server_id, date, name, map, version, max_players, perspective,
                                      password, players_peak, players_sum, checks, answered_checks,
                                      map_name, official, battleye, modded, time_accel, night_accel,
                                      queue_peak, rtt_ms_sum, rtt_checks, rtt_ms_min, rtt_ms_max)
        VALUES (%(sid)s, %(date)s, %(name)s, %(map)s, %(ver)s, %(maxp)s, %(persp)s, %(pw)s,
                %(p)s, %(p)s, 1, %(ans)s, %(map_name)s, %(official)s, %(battleye)s, %(modded)s,
                %(tacc)s, %(nacc)s, %(queue)s, %(rtt_sum)s, %(rtt_n)s, %(rtt_lo)s, %(rtt_hi)s)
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
            answered_checks = server_snapshots.answered_checks + EXCLUDED.answered_checks,
            map_name        = COALESCE(EXCLUDED.map_name, server_snapshots.map_name),
            official        = COALESCE(EXCLUDED.official, server_snapshots.official),
            battleye        = COALESCE(EXCLUDED.battleye, server_snapshots.battleye),
            modded          = COALESCE(EXCLUDED.modded, server_snapshots.modded),
            time_accel      = COALESCE(EXCLUDED.time_accel, server_snapshots.time_accel),
            night_accel     = COALESCE(EXCLUDED.night_accel, server_snapshots.night_accel),
            queue_peak      = GREATEST(server_snapshots.queue_peak, EXCLUDED.queue_peak),
            rtt_ms_sum      = coalesce(server_snapshots.rtt_ms_sum, 0) + coalesce(EXCLUDED.rtt_ms_sum, 0),
            rtt_checks      = coalesce(server_snapshots.rtt_checks, 0) + EXCLUDED.rtt_checks,
            rtt_ms_min      = LEAST(server_snapshots.rtt_ms_min, EXCLUDED.rtt_ms_min),
            rtt_ms_max      = GREATEST(server_snapshots.rtt_ms_max, EXCLUDED.rtt_ms_max)
        """,
        {"sid": server_id, "date": now.date(), "name": name or None, "map": map_ or None,
         "ver": version or None, "maxp": max_players, "persp": perspective, "pw": password,
         "p": players, "ans": 1 if online else 0, "map_name": map_name,
         "official": t.official if t else None, "battleye": t.battleye if t else None,
         "modded": t.modded if t else None, "tacc": t.time_accel if t else None,
         "nacc": t.night_accel if t else None, "queue": t.queue if t else None,
         "rtt_sum": rtt_ms if online else None, "rtt_n": 1 if online and rtt_ms is not None else 0,
         "rtt_lo": rtt_ms if online else None, "rtt_hi": rtt_ms if online else None},
    )


MAX_WORKSHOP_ID = 10**12   # Workshop ids are about 3.8e9 in 2026; anything far beyond is garbage


def record_mods(cur, server_id: int, now: dt.datetime | dt.date, mods: list[tuple[int, str]], source: str,
                hashes: list[int] | None = None, dlcs: list[str] | None = None) -> None:
    """A server's mod list as just read: replaces today's rows (lists change during the day),
    and keeps the current list on the server (mod_ids, hashes, DLC, checked/changed times).
    hashes and dlcs come only from A2S; a DZSA list leaves the last known ones."""
    if isinstance(now, dt.datetime):
        date, at = now.date(), now
    else:
        date, at = now, dt.datetime.combine(now, dt.time(), tzinfo=dt.timezone.utc)
    keep = [i for i, (wid, _) in enumerate(mods) if 0 < wid <= MAX_WORKSHOP_ID]
    if len(keep) < len(mods):   # a garbage id (seen Dec 2026) once failed a whole check's write
        log.warning("Server %s reports impossible Workshop ids %s; left out",
                    server_id, [wid for wid, _ in mods if not 0 < wid <= MAX_WORKSHOP_ID][:5])
        mods = [mods[i] for i in keep]
        if hashes:
            hashes = [hashes[i] if i < len(hashes) else None for i in keep]
    ids = [wid for wid, _ in mods]
    for wid, name in mods:
        cur.execute(
            """
            INSERT INTO mods (workshop_id, name_on_servers) VALUES (%s, %s)
            ON CONFLICT (workshop_id) DO UPDATE SET name_on_servers = EXCLUDED.name_on_servers
              WHERE EXCLUDED.name_on_servers <> '' AND mods.name_on_servers IS DISTINCT FROM EXCLUDED.name_on_servers
            """,
            (wid, name),
        )
    lst, hs, seen = [], [], set()
    for order, wid in enumerate(ids):
        if wid not in seen:
            seen.add(wid)
            lst.append(wid)
            hs.append(hashes[order] if hashes and order < len(hashes) else None)
    _store_list(cur, server_id, date, lst, hs if any(h is not None for h in hs) else None, source)
    cur.execute(
        """
        UPDATE servers SET
            mods_changed_at = CASE WHEN mod_ids IS DISTINCT FROM %(ids)s::bigint[] OR mods_checked_at IS NULL
                                   THEN %(at)s ELSE mods_changed_at END,
            mod_ids = %(ids)s::bigint[],
            mod_hashes = COALESCE(%(hashes)s::bigint[], CASE WHEN mod_ids = %(ids)s::bigint[] THEN mod_hashes END),
            dlcs = COALESCE(%(dlcs)s::text[], dlcs),
            mods_checked_at = %(at)s, mods_source = %(source)s
        WHERE id = %(sid)s
        """,
        {"ids": ids, "hashes": hashes, "dlcs": dlcs, "at": at, "source": source, "sid": server_id},
    )


def _store_list(cur, server_id: int, date: dt.date, ids: list[int], hashes: list | None, source: str) -> None:
    """Keep server_mod_lists current: the same list only gets a later end date (once a day), a new
    one a row of its own. A list that changes during the day replaces that day's."""
    cur.execute("SELECT from_date, to_date, mod_ids, hashes, source FROM server_mod_lists "
                "WHERE server_id = %s ORDER BY from_date DESC LIMIT 1", (server_id,))
    row = cur.fetchone()
    day = dt.timedelta(days=1)
    if row:
        first, last = row[0], row[1]
        same = (row[2], row[3], row[4]) == (ids, hashes, source)
        if last >= date and same:
            return
        if last == date - day and same:
            cur.execute("UPDATE server_mod_lists SET to_date = %s WHERE server_id = %s AND from_date = %s",
                        (date, server_id, first))
            return
        if last >= date > first:   # used until yesterday; today's list is the new one
            cur.execute("UPDATE server_mod_lists SET to_date = %s WHERE server_id = %s AND from_date = %s",
                        (date - day, server_id, first))
    cur.execute("""INSERT INTO server_mod_lists (server_id, from_date, to_date, mod_ids, hashes, source)
                   VALUES (%s, %s, %s, %s::bigint[], %s::bigint[], %s)
                   ON CONFLICT (server_id, from_date) DO UPDATE SET to_date = EXCLUDED.to_date,
                       mod_ids = EXCLUDED.mod_ids, hashes = EXCLUDED.hashes, source = EXCLUDED.source""",
                (server_id, date, date, ids, hashes, source))


def migrate_mod_lists(conn) -> int | None:
    """One-off: the day-by-day server_mods rows as server_mod_lists. The old table is left as it is.
    Every day's list is compared afterwards; on any difference nothing is kept and this raises."""
    if meta_get(conn, "mod_lists_migrated"):
        return None
    with conn.cursor() as cur:
        cur.execute("SET LOCAL max_parallel_workers_per_gather = 0")   # containers have little shared memory
        cur.execute("""
            CREATE TEMP TABLE _days ON COMMIT DROP AS
            SELECT server_id, date, array_agg(mod_id ORDER BY load_order, mod_id) AS ids,
                   array_agg(hash ORDER BY load_order, mod_id) AS hashes, min(source) AS source
            FROM server_mods GROUP BY server_id, date""")
        cur.execute("UPDATE _days SET hashes = NULL WHERE cardinality(array_remove(hashes, NULL)) = 0")
        cur.execute("""
            INSERT INTO server_mod_lists (server_id, from_date, to_date, mod_ids, hashes, source)
            SELECT server_id, min(date), max(date), min(ids), min(hashes), min(source)
            FROM (SELECT *, sum(new) OVER (PARTITION BY server_id ORDER BY date) AS spell
                  FROM (SELECT *, CASE WHEN lag(date) OVER w = date - 1 AND lag(ids) OVER w = ids
                                        AND lag(hashes) OVER w IS NOT DISTINCT FROM hashes
                                        AND lag(source) OVER w = source THEN 0 ELSE 1 END AS new
                        FROM _days WINDOW w AS (PARTITION BY server_id ORDER BY date)) a) b
            GROUP BY server_id, spell""")
        n = cur.rowcount
        cur.execute("""
            SELECT (SELECT count(*) FROM _days),
                   (SELECT coalesce(sum(to_date - from_date + 1), 0) FROM server_mod_lists),
                   (SELECT count(*) FROM _days d JOIN server_mod_lists l ON l.server_id = d.server_id
                      AND d.date BETWEEN l.from_date AND l.to_date AND l.mod_ids = d.ids
                      AND l.hashes IS NOT DISTINCT FROM d.hashes)""")
        days, covered, equal = cur.fetchone()
        if not days == covered == equal:
            conn.rollback()
            raise RuntimeError(f"Mod list copy doesn't match: {days} days, {covered} covered, {equal} equal")
    meta_set(conn, "mod_lists_migrated", f"{days} days in {n} rows")   # commits the copy with it
    log.info("Mod lists copied: %d server-days now in %d rows, all days checked equal", days, n)
    return n


def backfill_last_populated(conn) -> int:
    """One-off: servers.last_populated from the stored checks."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE servers s SET last_populated = p.t
            FROM (SELECT server_id, max(checked_at) AS t FROM player_checks
                  WHERE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) > 0
                  GROUP BY server_id) p
            WHERE p.server_id = s.id AND (s.last_populated IS NULL OR s.last_populated < p.t)""")
        n = cur.rowcount
    conn.commit()
    return n


def mods_needing_details(conn: psycopg.Connection) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT m.workshop_id FROM mods m LEFT JOIN mod_fetches f ON f.mod_id = m.workshop_id
            WHERE coalesce(f.fetched_at, m.details_fetched_at) IS NULL
               OR coalesce(f.fetched_at, m.details_fetched_at) < now() - make_interval(hours => %s)
            """,
            (config.WORKSHOP_REFRESH_HOURS,),
        )
        return [r[0] for r in cur.fetchall()]


def busy_mods_needing_details(conn: psycopg.Connection, hours: float) -> list[int]:
    """Mods on servers that had players in the last day whose Workshop details are older than
    `hours` (so 'update available' stays accurate for the mods people actually join with)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT m.workshop_id FROM mods m LEFT JOIN mod_fetches f ON f.mod_id = m.workshop_id
            WHERE m.workshop_id IN (SELECT DISTINCT unnest(mod_ids) FROM servers
                                    WHERE last_populated > now() - interval '24 hours')
              AND (coalesce(f.fetched_at, m.details_fetched_at) IS NULL
                   OR coalesce(f.fetched_at, m.details_fetched_at) < now() - make_interval(secs => %s))
            """,
            (hours * 3600,),
        )
        return [r[0] for r in cur.fetchall()]


def save_workshop_items(conn: psycopg.Connection, items) -> None:
    def ts(v):
        return dt.datetime.fromtimestamp(v, dt.timezone.utc) if v else None

    today = dt.datetime.now(dt.timezone.utc).date()

    with conn.cursor() as cur:
        for it in items:
            cur.execute(
                """
                INSERT INTO mods (workshop_id, title, author_steam_id, tags, file_size, created_at,
                                  updated_at, subscribers, lifetime_subscribers, favourites, views,
                                  status, preview_url, short_description, details_fetched_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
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
                    preview_url = COALESCE(EXCLUDED.preview_url, mods.preview_url),
                    short_description = COALESCE(EXCLUDED.short_description, mods.short_description),
                    details_fetched_at = now()
                WHERE mods.details_fetched_at IS NULL
                   OR mods.details_fetched_at < now() - make_interval(hours => %s)
                   OR (mods.title, mods.author_steam_id, mods.tags, mods.file_size, mods.created_at,
                       mods.updated_at, mods.status, mods.preview_url, mods.short_description)
                      IS DISTINCT FROM
                      (COALESCE(EXCLUDED.title, mods.title), COALESCE(EXCLUDED.author_steam_id, mods.author_steam_id),
                       COALESCE(EXCLUDED.tags, mods.tags), COALESCE(EXCLUDED.file_size, mods.file_size),
                       COALESCE(EXCLUDED.created_at, mods.created_at), COALESCE(EXCLUDED.updated_at, mods.updated_at),
                       EXCLUDED.status, COALESCE(EXCLUDED.preview_url, mods.preview_url),
                       COALESCE(EXCLUDED.short_description, mods.short_description))
                """,
                (it.workshop_id, it.title, it.author_steam_id, it.tags, it.file_size,
                 ts(it.created_at), ts(it.updated_at), it.subscribers, it.lifetime_subscribers,
                 it.favourites, it.views, it.status, getattr(it, "preview_url", None),
                 getattr(it, "short_description", None), config.WORKSHOP_REFRESH_HOURS),
            )
            cur.execute("""INSERT INTO mod_fetches (mod_id, fetched_at) VALUES (%s, now())
                           ON CONFLICT (mod_id) DO UPDATE SET fetched_at = now()""", (it.workshop_id,))
            cur.execute(
                """
                INSERT INTO mod_daily (mod_id, date, subscribers, lifetime_subscribers, favourites, views)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (mod_id, date) DO UPDATE SET
                    subscribers = COALESCE(EXCLUDED.subscribers, mod_daily.subscribers),
                    lifetime_subscribers = COALESCE(EXCLUDED.lifetime_subscribers, mod_daily.lifetime_subscribers),
                    favourites = COALESCE(EXCLUDED.favourites, mod_daily.favourites),
                    views = COALESCE(EXCLUDED.views, mod_daily.views)
                WHERE (mod_daily.subscribers, mod_daily.lifetime_subscribers, mod_daily.favourites, mod_daily.views)
                      IS DISTINCT FROM
                      (COALESCE(EXCLUDED.subscribers, mod_daily.subscribers),
                       COALESCE(EXCLUDED.lifetime_subscribers, mod_daily.lifetime_subscribers),
                       COALESCE(EXCLUDED.favourites, mod_daily.favourites), COALESCE(EXCLUDED.views, mod_daily.views))
                """,
                (it.workshop_id, today, it.subscribers, it.lifetime_subscribers, it.favourites, it.views),
            )
            if it.updated_at:
                cur.execute(
                    """INSERT INTO mod_updates (mod_id, updated_at, file_size) VALUES (%s, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (it.workshop_id, ts(it.updated_at), it.file_size),
                )
            if it.requires is not None:
                cur.execute("SELECT requires_mod_id FROM mod_dependencies WHERE mod_id = %s", (it.workshop_id,))
                if {r[0] for r in cur.fetchall()} == set(it.requires):
                    continue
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
        cur.execute("DELETE FROM launcher_reports WHERE received_at < now() - interval '30 days'")
    conn.commit()
    return n


def record_farms(conn, farms: dict, answered: dict[str, int], queried: dict[str, int],
                 now: dt.datetime) -> None:
    """Upsert one row per farm IP; `answered`/`queried` count the sampled listings per IP."""
    rows = []
    for ip, f in farms.items():
        sc = f.scripts
        rows.append((ip, now, now, f.count, f.count, f.empty, f.steam_players, f.maps,
                     f.name_samples, sc.get("han", 0), sc.get("kana", 0), sc.get("hangul", 0),
                     queried.get(ip, 0), answered.get(ip, 0)))
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO farms (ip, first_seen, last_seen, listings, listings_peak, empty_listings,
                               steam_players, maps, name_samples, han_names, kana_names,
                               hangul_names, sample_queried, sample_answered)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ip) DO UPDATE SET
                last_seen = EXCLUDED.last_seen, listings = EXCLUDED.listings,
                listings_peak = GREATEST(farms.listings_peak, EXCLUDED.listings_peak),
                empty_listings = EXCLUDED.empty_listings, steam_players = EXCLUDED.steam_players,
                maps = EXCLUDED.maps, name_samples = EXCLUDED.name_samples,
                han_names = EXCLUDED.han_names, kana_names = EXCLUDED.kana_names,
                hangul_names = EXCLUDED.hangul_names, sample_queried = EXCLUDED.sample_queried,
                sample_answered = EXCLUDED.sample_answered
            """,
            rows,
        )
        cur.executemany(
            """
            INSERT INTO farm_daily (ip, date, listings_peak, checks) VALUES (%s, %s, %s, 1)
            ON CONFLICT (ip, date) DO UPDATE SET
                listings_peak = GREATEST(farm_daily.listings_peak, EXCLUDED.listings_peak),
                checks = farm_daily.checks + 1
            """,
            [(ip, now.date(), f.count) for ip, f in farms.items()],
        )
    conn.commit()


_SCRIPT_RE = {  # PostgreSQL regexes matching farms.script_of()
    "kana": r"[\u3040-\u30ff]",
    "hangul": r"[\uac00-\ud7af\u1100-\u11ff]",
    "han": r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]",
}


def mark_excluded(conn, scripts: set[str]) -> int:
    """Flag stored servers whose current name uses an excluded script (they stay in the table)."""
    n = 0
    with conn.cursor() as cur:
        for script in scripts & set(_SCRIPT_RE):
            cond = f"current_name ~ '{_SCRIPT_RE[script]}'"
            if script == "han":  # Japanese / Korean names that also use Han characters are not Chinese
                cond += f" AND current_name !~ '{_SCRIPT_RE['kana']}' AND current_name !~ '{_SCRIPT_RE['hangul']}'"
            cur.execute(f"UPDATE servers SET excluded = %s WHERE excluded IS NULL AND {cond}",
                        (f"{script}_name",))
            n += cur.rowcount
    conn.commit()
    return n


def close_interrupted_runs(conn) -> int:
    """Runs left unfinished by a restart are marked as interrupted."""
    with conn.cursor() as cur:
        cur.execute("UPDATE scan_runs SET finished_at = now(), error = 'interrupted (scanner restarted)' "
                    "WHERE finished_at IS NULL")
        n = cur.rowcount
    conn.commit()
    return n


def mark_farm_listings(conn) -> int:
    """Stored servers on a current farm IP that this check did not list as real (they were
    farm listings stored before farm handling, or have gone empty) are marked excluded."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE servers s SET excluded = 'farm_listing'
            FROM farms f
            WHERE s.ip = f.ip AND s.excluded IS NULL
              AND f.last_seen > now() - interval '26 hours'
              AND s.last_seen < f.last_seen
            """
        )
        n = cur.rowcount
    conn.commit()
    return n


def seed_mod_history(conn) -> tuple[int, int]:
    """Start mod_daily / mod_updates from what the mods table already holds (idempotent)."""
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO mod_daily (mod_id, date, subscribers, lifetime_subscribers, favourites, views)
                       SELECT workshop_id, (details_fetched_at AT TIME ZONE 'UTC')::date, subscribers,
                              lifetime_subscribers, favourites, views
                       FROM mods WHERE details_fetched_at IS NOT NULL AND subscribers IS NOT NULL
                       ON CONFLICT DO NOTHING""")
        daily = cur.rowcount
        cur.execute("""INSERT INTO mod_updates (mod_id, updated_at, file_size, first_seen)
                       SELECT workshop_id, updated_at, file_size, coalesce(details_fetched_at, now())
                       FROM mods WHERE updated_at IS NOT NULL
                       ON CONFLICT DO NOTHING""")
        updates = cur.rowcount
    conn.commit()
    return daily, updates


def meta_get(conn, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM meta WHERE key = %s", (key,))
        r = cur.fetchone()
    return r[0] if r else None


def meta_set(conn, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO meta (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
    conn.commit()


def label_unknown_community(conn) -> int:
    """Games with no official servers (7 Days to Die): servers stored without a kind."""
    with conn.cursor() as cur:
        cur.execute("UPDATE servers SET is_official = false WHERE is_official IS NULL")
        n = cur.rowcount
    conn.commit()
    return n


def refresh_names(conn, today: dt.date) -> int:
    """Re-parse stored current names (after a parser change, or on first run)."""
    from . import names
    with conn.cursor() as cur:
        cur.execute("SELECT id, current_name FROM servers WHERE current_name IS NOT NULL "
                    "AND last_seen > now() - interval '3 days'")
        rows = []
        for sid, name in cur.fetchall():
            ni = names.parse(name, today)
            rows.append((ni.discord, ni.wipe_date, ni.fresh_claim, today, sid))
        cur.executemany("""UPDATE servers SET discord = coalesce(%s, discord),
                               wipe_date = CASE WHEN %s::date IS NULL THEN wipe_date
                                                ELSE GREATEST(%s::date, wipe_date) END,
                               fresh_wipe_since = CASE WHEN %s THEN coalesce(fresh_wipe_since, %s) END
                           WHERE id = %s""",
                        [(d, w, w, f, t, sid) for d, w, f, t, sid in rows])
        cur.execute("""INSERT INTO server_wipes (server_id, wipe_date, source, first_seen, last_seen)
                       SELECT id, wipe_date, 'dated', now(), now() FROM servers WHERE wipe_date IS NOT NULL
                       UNION ALL
                       SELECT id, fresh_wipe_since, 'claim', now(), now() FROM servers
                       WHERE fresh_wipe_since IS NOT NULL AND wipe_date IS NULL
                       ON CONFLICT DO NOTHING""")
    conn.commit()
    return len(rows)


def bump_steam_peak(conn, date: dt.date, players: int | None) -> None:
    """Highest Steam-wide DayZ player count seen at any check that day."""
    if players is None:
        return
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO daily_stats (date, steam_peak_players) VALUES (%s, %s)
                       ON CONFLICT (date) DO UPDATE SET steam_peak_players =
                           GREATEST(daily_stats.steam_peak_players, EXCLUDED.steam_peak_players)""",
                    (date, players))
    conn.commit()
