"""Full daily scan and light player-count check."""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
from collections import Counter
from dataclasses import dataclass

import httpx

from . import (a2s, analysis, asa, busy, changes, config, conn_times, current, dayz_rules,
               dayz_tags, db, dzsa, farms, flat_counts, hosting, hosts, hosts_month, ip_farms, left_out,
               list_guard, maps, mod_report, mod_usage, mod_versions, mod_weekly, moves,
               name_counts, names, networks, new_maps, owners, playerlist, pz, rdap, restarts, rust_details, rust_tags, scum,
               scum_master, sdtd, sdtd_list, status, steam, suspect_counts, totals, updates, uptime,
               wipe_next, wipes)

log = logging.getLogger(__name__)
GAME = config.GAME


@dataclass
class Result:
    listed: steam.ListedServer
    info: a2s.ServerInfo | None = None
    mods: list[tuple[int, str]] | None = None
    mods_source: str | None = None
    rules_error: str | None = None
    farm: bool = False   # a sampled listing from a server farm: info only, not stored as a server
    plist: playerlist.ListSummary | None = None   # A2S_PLAYER summary (counts only)
    settings: dict[str, str] | None = None   # 7 Days to Die, SCUM: A2S_RULES as key/value settings
    mod_hashes: list[int] | None = None   # DayZ: per mod, as the server reports it (A2S only)
    dlcs: list[str] | None = None         # DayZ: DLC the server needs (A2S only)
    server_id: int | None = None   # set once stored (_write_results)
    details: dict | None = None    # Rust: what its rules say (rust_details.parse)
    inflated: bool = False   # server known to inflate its own count (suspect_counts.py): use Steam's

    @property
    def list_verdict(self) -> str | None:
        if not self.info:
            return None
        v = playerlist.verdict(self.info.players, self.listed.players, self.plist)
        # a matching player list doesn't count for a server known to inflate its count: the
        # honest count then falls back to the lower of its own and Steam's figure
        return "inflated" if self.inflated and v == "confirmed" else v


def perspective(tags: str) -> str | None:
    return dayz_tags.parse(tags).perspective


def parse_tags(raw: str | None, name: str | None, settings: dict | None = None):
    """This game's tags: dayz_tags.DayZTags, rust_tags.RustTags, sdtd.SdtdTags or scum.ScumTags
    (same core fields). 7 Days to Die's come from its settings (A2S_RULES), SCUM's mostly from
    the name."""
    if config.IS_SCUM:
        return scum.parse(settings, raw, name)
    if config.IS_ASA:
        return asa.parse(settings, name) if settings else None
    if config.IS_SDTD:
        return sdtd.parse(settings) if settings else None
    if config.IS_PZ:
        return pz.parse(settings, raw, name)
    if not raw:
        return None
    return dayz_tags.parse(raw) if config.IS_DAYZ else rust_tags.parse(raw, name)


def uncap_rust_counts(info) -> None:
    """Rust answers A2S_INFO with players and max players capped at about 250 (one byte),
    while its keywords carry the real figures (cp, mp). BattleMetrics showed servers averaging
    1,000+ players that we read as 253. The keywords win when they are higher."""
    tags = rust_tags.parse(info.keywords) if info.keywords else None
    if tags is None:
        return
    if tags.players is not None and tags.players > info.players:
        info.players = tags.players
    if tags.max_players is not None and tags.max_players > info.max_players:
        info.max_players = tags.max_players


def display_map(map_raw: str, map_original: str, name: str | None) -> str | None:
    if config.IS_DAYZ:
        return maps.display_name(map_raw, name)
    if config.IS_ASA:   # TheIsland_WP -> The Island
        return asa.map_display(map_original)
    return map_original.strip() or None


async def _retry(coro_factory, retries: int):
    last = None
    for _ in range(retries + 1):
        try:
            return await coro_factory()
        except (asyncio.TimeoutError, a2s.A2SError, OSError) as e:
            last = e
    raise last


async def _paced(items, worker, rate: float, concurrency: int):
    """Start `worker(item)` for every item at `rate` per second, at most `concurrency` at once."""
    sem = asyncio.Semaphore(concurrency)
    tasks = []

    async def run(item):
        async with sem:
            await worker(item)

    interval = 1.0 / rate if rate > 0 else 0
    for i, item in enumerate(items):
        tasks.append(asyncio.create_task(run(item)))
        if interval:
            await asyncio.sleep(interval)
        if i and i % 2000 == 0:
            log.info("  started %d / %d", i, len(items))
    await asyncio.gather(*tasks)


async def _query_server(res: Result, want_rules: bool | str, players: str | None = None) -> None:
    """players: 'all' asks every answering server for its player list; 'occupied' those with
    players by either count or claiming more than Steam lists (restart times and the fake
    check); None never. want_rules: True, False, or 'occupied' (DayZ mod lists of servers with
    players, every light check)."""
    if res.farm or not (config.IS_DAYZ or config.IS_RUST or config.WANTS_SETTINGS):   # DayZ mods, 7DTD settings, Rust details
        want_rules = False
    s = res.listed
    if config.IS_SCUM:   # no A2S: everything comes with the master list
        res.info = scum_master.info_for(s)
        rec = scum_master.record_for(s)
        res.settings = rec.settings() if rec else None
        return
    if config.IS_ASA:    # nor for ARK: Wildcard's list entry has it all
        res.info = asa.info_for(s)
        e = asa.entry_for(s)
        res.settings = e.settings() if e else None
        return
    t = config.QUERY_TIMEOUT
    try:
        res.info = await _retry(lambda: a2s.query_info(s.ip, s.query_port, t), config.QUERY_RETRIES)
    except Exception:  # noqa: BLE001 - offline or not answering
        return
    if config.IS_RUST:
        uncap_rust_counts(res.info)
    if config.IS_PZ:   # A2S's version field always says 1.0.0.0; the build is in the keywords
        res.info.version = pz.build_of(res.info.keywords) or res.info.version
    suspect = res.info.players > (s.players or 0) + config.INFLATION_MARGIN
    occupied = suspect or res.info.players > 0 or (s.players or 0) > 0
    if not res.farm and (players == "all" or (players == "occupied" and occupied)):
        try:
            res.plist = playerlist.ListSummary.of(
                await _retry(lambda: a2s.query_players(s.ip, s.query_port, t), config.QUERY_RETRIES))
        except Exception:  # noqa: BLE001 - some servers don't answer player queries
            pass
    if not want_rules or (want_rules == "occupied" and not occupied):
        return
    try:
        raw = await _retry(lambda: a2s.query_rules(s.ip, s.query_port, t), config.QUERY_RETRIES)
        if config.IS_RUST:
            res.details = rust_details.parse(sdtd.decode(raw))
            return
        if config.WANTS_SETTINGS:
            res.settings = pz.decode(raw) if config.IS_PZ else sdtd.decode(raw)
            return
        decoded = dayz_rules.decode(raw)
        mods = [m for m in decoded.mods if m.workshop_id > 0 and not m.dlc]
        res.mods = [(m.workshop_id, m.name) for m in mods]
        res.mod_hashes = [m.hash for m in mods]
        res.dlcs = sorted({dayz_rules.dlc_slug(m.name) for m in decoded.mods if m.dlc})
        res.mods_source = "a2s"
    except Exception as e:  # noqa: BLE001
        res.rules_error = type(e).__name__


async def _dzsa_pass(client: httpx.AsyncClient, results: list[Result]) -> int:
    targets = [r for r in results if r.info and r.mods is None]
    if not targets or not config.DZSA_ENABLED or not config.IS_DAYZ:
        return 0
    log.info("Asking DZSA for %d mod lists A2S couldn't decode", len(targets))
    used = 0

    async def work(r: Result):
        nonlocal used
        mods = await dzsa.get_mods(client, r.listed.ip, r.listed.query_port)
        if mods is not None:
            r.mods, r.mods_source = mods, "dzsa"
            used += 1

    await _paced(targets, work, config.DZSA_RATE, 5)
    return used


async def _hosting(conn, client, results: list[Result], farm_map) -> None:
    """Hosting lookup for new IPs. Never fails the scan."""
    try:
        ips = {r.listed.ip for r in results} | set(farm_map)
        n = await hosting.enrich(conn, client, ips)
        if n:
            log.info("Stored hosting details for %d IPs", n)
        r = await rdap.enrich(conn, client, ips)
        if n or r["looked_up"] or r["from_cache"]:
            hosting.remap(conn)   # block holders can name the provider
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Hosting lookup failed")


def after_check(conn, checked_at: dt.datetime) -> None:
    """History kept after each check: restarts and permanent totals. Never fails the scan."""
    try:
        restarts.run(conn, checked_at)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Restart detection failed")
    try:
        n = totals.record(conn, checked_at)
        log.info("Stored %d total rows for this check", n)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Check totals failed")
    if config.IS_DAYZ:   # mod versions: hashes, current versions, outdated mods (mod_versions.py)
        mod_versions.record_and_log(conn, checked_at)
    try:   # typical players through the day, once a day (busy.py)
        if busy.due(conn, checked_at):
            log.info("Typical players through the day updated for %d servers", busy.update(conn, checked_at))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Typical players update failed")
    if config.IS_DAYZ:
        try:   # daily mod report (mod_report.py)
            if mod_report.due(conn, checked_at):
                mod_report.run_and_log(conn, checked_at)
        except Exception:  # noqa: BLE001
            conn.rollback()
            log.exception("Mod report failed")
        mod_weekly.run_and_log(conn, checked_at)   # figures for the public weekly report
        new_maps.run_and_log(conn, checked_at)   # new maps and how they do after their launch
    if config.IS_ASA or config.IS_PZ:
        try:   # daily mod usage from our own mod history (mod_usage.py)
            if mod_usage.due(conn, checked_at):
                mod_usage.run_and_log(conn, checked_at)
        except Exception:  # noqa: BLE001
            conn.rollback()
            log.exception("Mod usage report failed")
    if config.IS_RUST:
        wipe_next.run(conn, checked_at)   # before the live table is rebuilt from it
    try:
        n = current.refresh(conn, checked_at)
        log.info("Current state rebuilt for the API: %d servers", n)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Current state refresh failed")
    log_left_out(conn)
    if moves.due(conn, checked_at):   # servers that changed address (moves.py); measured only
        moves.run(conn, checked_at)
    hosts.run_and_log(conn, checked_at)   # turnover per hosting company, once a day
    hosts_month.run_and_log(conn, checked_at)   # and the month so far
    owners.tidy(conn, checked_at)   # servers whose owner has to prove them again
    status.note_backups(conn)
    updates.run_and_log(conn, checked_at)   # who has moved to a new game version
    wipes.run_and_log(conn, checked_at)   # players before and after each wipe


def log_left_out(conn) -> None:
    """Servers with players that the feed leaves out (left_out.py); games on Steam's list only."""
    if config.LIST_ONLY:
        return
    try:
        left_out.run_and_log(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Left-out report failed")


def analyse(conn) -> None:
    """Phase 2 after a scan (and at start-up). A failure here must never fail the scan itself."""
    try:
        n = db.mark_farm_listings(conn)
        if n:
            log.info("Marked %d stored servers as farm listings", n)
        if config.EXCLUDE_NAME_SCRIPTS:
            n = db.mark_excluded(conn, config.EXCLUDE_NAME_SCRIPTS)
            if n:
                log.info("Marked %d stored servers as excluded by name script", n)
        networks.evaluate(conn)
        if config.IS_SCUM:   # player counts that never move (flat_counts.py)
            flat_counts.evaluate(conn)
        if config.IS_DAYZ:   # ~20 never-populated servers per IP (ip_farms.py)
            ip_farms.evaluate(conn)
        analysis.run(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Trust analysis failed")
    if config.IS_RUST:
        try:   # typical connected times, to find bots (conn_times.py); measured only
            conn_times.run_and_log(conn)
        except Exception:  # noqa: BLE001
            conn.rollback()
            log.exception("Connected-time report failed")
    try:   # servers that inflate their own player count get Steam's (suspect_counts.py)
        suspect_counts.apply(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Inflated-count check failed")


async def _list_servers(client: httpx.AsyncClient):
    """Steam list split into real listings and farms, plus Result objects for both."""
    listed_all = await steam.get_server_list(client)
    if config.IS_PZ:   # friends' games (hidden, or run from a player's own game) are left out
        n = len(listed_all)
        listed_all = [dataclasses.replace(s, version=pz.build_of(s.gametype) or s.version)
                      for s in listed_all if pz.keep_listing(s.gametype)]
        log.info("Project Zomboid: %d of %d listings are public dedicated servers "
                 "(hidden or player-hosted left out)", len(listed_all), n)
    if config.IS_ASA:   # Wildcard's lists aren't open to fake listings; Nitrado runs ~30 per IP
        real, farm_map = list(listed_all), {}
    else:
        real, farm_map = farms.split(listed_all)
    excluded = [s for s in real if farms.script_of(s.name) in config.EXCLUDE_NAME_SCRIPTS]
    if excluded:
        real = [s for s in real if farms.script_of(s.name) not in config.EXCLUDE_NAME_SCRIPTS]
    samples = [Result(s, farm=True) for f in farm_map.values() for s in f.sample(config.FARM_SAMPLE)]
    farm_listings = sum(f.count for f in farm_map.values())
    real_scripts = Counter(farms.script_of(s.name) for s in real + excluded)
    farm_scripts = sum((f.scripts for f in farm_map.values()), Counter())
    log.info("%s lists %d entries: %d real servers, %d farm listings on %d farm IPs",
             "SCUM's master list" if config.IS_SCUM else "ARK's server lists" if config.IS_ASA else "Steam", len(listed_all), len(real), farm_listings, len(farm_map))
    log.info("Names in Chinese characters: %d real servers, %d farm listings "
             "(Japanese kana: %d / %d, Korean: %d / %d)",
             real_scripts["han"], farm_scripts["han"], real_scripts["kana"], farm_scripts["kana"],
             real_scripts["hangul"], farm_scripts["hangul"])
    if config.EXCLUDE_NAME_SCRIPTS:
        log.info("Left out %d servers named in excluded scripts (%s)",
                 len(excluded), ", ".join(sorted(config.EXCLUDE_NAME_SCRIPTS)))
    return listed_all, real, farm_map, [Result(s) for s in real], samples, excluded


def _save_farms(conn, farm_map, samples: list[Result], now: dt.datetime) -> None:
    queried = Counter(r.listed.ip for r in samples)
    answered = Counter(r.listed.ip for r in samples if r.info)
    db.record_farms(conn, farm_map, answered, queried, now)


def _write_results(conn, results: list[Result], now: dt.datetime, with_mods: bool) -> None:
    with conn.cursor() as cur:
        inflated = suspect_counts.flagged(cur)
        for r in results:
            s, info = r.listed, r.info
            raw_tags = info.keywords if info and info.keywords else s.gametype
            name = info.name if info else s.name
            tags = parse_tags(raw_tags, name, r.settings)
            map_original = info.map if info else s.map
            map_raw = map_original.lower()
            map_name = display_map(map_raw, map_original, name)
            name_info = names.parse(name, now.date()) if name else None
            if name_info is not None and not name_info.discord:   # website or description; Rust owners use the map name
                link = (getattr(tags, "discord", None) or names.discord(map_original)
                        or (r.details or {}).get("discord"))
                name_info = dataclasses.replace(name_info, discord=link)
            born = getattr(tags, "born", None)
            if born and name_info is not None:   # Rust reports its last wipe exactly
                name_info = dataclasses.replace(name_info, wipe_date=born.date(), wipe_source="born",
                                                fresh_claim=False)
            sid = db.upsert_server(
                cur, GAME, s.ip, s.query_port, s.game_port or (info.game_port if info else None),
                s.steam_id or (str(info.steam_id) if info and info.steam_id else None),
                name, map_raw, (info.version if info else s.version), now, answered=info is not None,
                map_name=map_name, is_official=tags.official if tags else (False if config.WANTS_SETTINGS else None),
                tags=tags.tags if tags else None,
                name_info=name_info, wiped_at=born, settings=r.settings,
                keep_discord=config.IS_RUST and r.details is None,   # its description wasn't read this time
            )
            r.server_id = sid
            r.inflated = sid in inflated
            if config.IS_SDTD:   # world day, XP, loot, blood moon ... from the list entry
                li = sdtd_list.parse(s.gametype, s.game_port, s.max_players)
                cur.execute("UPDATE servers SET list_info = %s WHERE id = %s", (json.dumps(li) if li else None, sid))
            db.record_check(
                cur, sid, now,
                steam_players=s.players,
                a2s_players=info.players if info else None,
                max_players=info.max_players if info else s.max_players,
                online=info is not None,
                name=info.name if info else s.name,
                map_=(info.map if info else s.map).lower(),
                version=info.version if info else s.version,
                perspective=tags.perspective if tags else None,
                password=info.password if info else None,
                tags=tags, map_name=map_name,
                plist=r.plist, list_verdict=r.list_verdict,
                rtt_ms=info.rtt_ms if info else None,
            )
            if with_mods and r.mods is not None:
                db.record_mods(cur, sid, now, r.mods, r.mods_source, r.mod_hashes, r.dlcs)
            elif config.IS_ASA or config.IS_PZ:   # mod history from the list entry / A2S_RULES
                mods = (asa.mod_list if config.IS_ASA else pz.mod_list)(r.settings)
                if mods is not None:
                    db.record_mods(cur, sid, now, mods, "list" if config.IS_ASA else "rules")
    conn.commit()


async def full_scan() -> None:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    conn = db.connect()
    run_id = db.start_run(conn, "full")
    log.info("Full scan %d starting", run_id)
    try:
        async with httpx.AsyncClient(headers={"User-Agent": "LauncherDB scanner"}) as client:
            listed_all, listed, farm_map, results, samples, hidden = await _list_servers(client)
            list_guard.check(conn, "full", len(listed))
            await _paced(results + samples, lambda r: _query_server(r, want_rules=True, players="all"),
                         0 if config.LIST_ONLY else config.QUERY_RATE, config.QUERY_CONCURRENCY)
            await name_counts.count(conn, hidden, now)   # hidden by name: counted, never shown
            answered = sum(1 for r in results if r.info)
            decoded = sum(1 for r in results if r.mods_source == "a2s")
            if config.IS_DAYZ:
                log.info("%d answered, %d mod lists decoded from A2S", answered, decoded)
            else:
                log.info("%d answered", answered)
            if config.IS_SCUM:   # what the master record's undocumented fields look like
                scum.log_fields(results)

            dzsa_used = await _dzsa_pass(client, results)
            _write_results(conn, results, now, with_mods=config.IS_DAYZ)
            if config.IS_RUST:
                rust_details.store(conn, results, now)
            changes.record(conn, results, now)
            owners.seen(conn, [(r.server_id, r.info.name) for r in results if r.info])
            await uptime.after_regular(conn, results, now)
            _save_farms(conn, farm_map, samples, now)
            await _hosting(conn, client, results, farm_map)

            items = []
            if config.IS_DAYZ:   # server mods come from the Steam Workshop
                ids = db.mods_needing_details(conn)
                log.info("Fetching Workshop details for %d mods", len(ids))
                items = await steam.get_workshop_details(client, ids)
                db.save_workshop_items(conn, items)

            total_players = await steam.get_current_players(client)
            db.save_daily_stats(
                conn, now.date(),
                servers_listed=len(listed),
                servers_answered=answered,
                mod_lists_a2s=decoded,
                mod_lists_dzsa=dzsa_used,
                steam_listed_players=sum(r.listed.players for r in results),
                a2s_players=sum(r.info.players for r in results if r.info),
                players=sum(playerlist.honest_count(r.info.players if r.info else None,
                                                    r.listed.players, r.list_verdict)
                            for r in results),
                steam_total_players=total_players,
                farm_ips=len(farm_map),
                farm_listings=sum(f.count for f in farm_map.values()),
                excluded_listings=len(hidden),
            )
            db.bump_steam_peak(conn, now.date(), total_players)
            removed = db.roll_up_old_checks(conn)
            if removed:
                log.info("Removed %d player checks older than 90 days", removed)

        db.finish_run(conn, run_id, servers_listed=len(listed), servers_queried=len(results),
                      servers_answered=answered, rules_decoded=decoded, dzsa_used=dzsa_used,
                      mods_fetched=len(items), steam_listings=len(listed_all),
                      farm_ips=len(farm_map), farm_listings=sum(f.count for f in farm_map.values()),
                      excluded_listings=len(hidden), steam_total_players=total_players)
        log.info("Full scan %d done", run_id)
        analyse(conn)
        after_check(conn, now)
    except Exception as e:
        log.exception("Full scan %d failed", run_id)
        conn.rollback()
        db.finish_run(conn, run_id, error=f"{type(e).__name__}: {e}")
    finally:
        conn.close()


async def _refresh_busy_mods(conn, client: httpx.AsyncClient) -> None:
    """Workshop details (size, last update, removed/banned) for mods on servers with players,
    if older than WORKSHOP_BUSY_REFRESH_HOURS: launchers compare them with what's installed."""
    ids = db.busy_mods_needing_details(conn, config.WORKSHOP_BUSY_REFRESH_HOURS)
    if ids:
        items = await steam.get_workshop_details(client, ids)
        db.save_workshop_items(conn, items)
        log.info("Workshop details refreshed for %d mods on busy servers", len(items))


async def light_check() -> None:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    conn = db.connect()
    run_id = db.start_run(conn, "light")
    log.info("Light check %d starting", run_id)
    try:
        async with httpx.AsyncClient(headers={"User-Agent": "LauncherDB scanner"}) as client:
            listed_all, listed, farm_map, results, samples, hidden = await _list_servers(client)
            list_guard.check(conn, "light", len(listed))
            rules = "occupied" if config.IS_DAYZ and config.LIGHT_MOD_LISTS else False
            want = "occupied" if config.IS_RUST else rules   # Rust: details of servers with players
            await _paced(results + samples, lambda r: _query_server(r, want_rules=want, players="occupied"),
                         0 if config.LIST_ONLY else config.QUERY_RATE * 2, config.QUERY_CONCURRENCY)
            await name_counts.count(conn, hidden, now)   # hidden by name: counted, never shown
            answered = sum(1 for r in results if r.info)
            if rules:   # DayZ: fresh mod lists for servers with players, every check
                read = [r for r in results if r.mods is not None]
                await _dzsa_pass(client, [r for r in results if r.info and r.info.players > 0 and r.mods is None
                                          and getattr(r, "rules_error", None)])
                log.info("Mod lists read for %d servers with players (%d via DZSA)",
                         sum(1 for r in results if r.mods is not None),
                         sum(1 for r in results if r.mods is not None) - len(read))
            _write_results(conn, results, now, with_mods=bool(rules))
            if config.IS_RUST:
                rust_details.store(conn, results, now)
            changes.record(conn, results, now)
            owners.seen(conn, [(r.server_id, r.info.name) for r in results if r.info])
            await uptime.after_regular(conn, results, now)
            if rules:
                await _refresh_busy_mods(conn, client)
            _save_farms(conn, farm_map, samples, now)
            await _hosting(conn, client, results, farm_map)
            farm_listings = sum(f.count for f in farm_map.values())
            total_players = await steam.get_current_players(client)
            db.save_daily_stats(conn, now.date(), farm_ips=len(farm_map), farm_listings=farm_listings,
                                excluded_listings=len(hidden))
            db.bump_steam_peak(conn, now.date(), total_players)
        db.finish_run(conn, run_id, servers_listed=len(listed), servers_queried=len(results),
                      servers_answered=answered, steam_listings=len(listed_all),
                      farm_ips=len(farm_map), farm_listings=farm_listings,
                      excluded_listings=len(hidden), steam_total_players=total_players)
        log.info("Light check %d done: %d listed, %d answered", run_id, len(listed), answered)
        analyse(conn)
        after_check(conn, now)
    except Exception as e:
        log.exception("Light check %d failed", run_id)
        conn.rollback()
        db.finish_run(conn, run_id, error=f"{type(e).__name__}: {e}")
    finally:
        conn.close()
