"""The DayZ server feed in the GameHub launcher's format (GET /v1/servers).

GameHub (a DayZ launcher with its own mod manager) reads one JSON document with every
server, then the names and sizes of every mod those servers use:

    {"generatedAt": <ms>, "servers": [...], "modNames": {id: name}, "modSizes": {id: bytes}}

Each server carries the fields GameHub reads (address "ip:gamePort", queryPort, name, map,
players, maxPlayers, queue, version, perspective, gameTime, battlEye, modded, modIds,
modsCheckedAt, modsIncomplete, passwordProtected, region, discord, dlcs, lastPopulated),
plus LauncherDB's own extras, which GameHub ignores until it uses them: id, trust,
official, country, modsChangedAt, restartEveryMin, nextRestartAt (ms, from the detected
restart schedule; restarts.py), wipeDate, typicalPlayers and busiestHourUtc (only when the server
had players in the last 14 days: median players per 2-hour slot of the day in UTC, slot 0 =
00:00-01:59; busy.py), discord.members and discord.online (Discord's approximate counts once the
invite was looked up; discord_invites.py), and modsOutdated (only when
non-empty: mods the server runs in a version older than the Workshop's; a player with the
current version may be refused (servers that enforce equal mods) or kicked for a data mismatch;
see mod_versions.py). Server-level extras next to
modNames/modSizes: modUpdated (unix seconds) and modStatus (only for mods that are not
public on the Workshop: removed, banned, hidden; IDs below that never existed on the
Workshop are servers' own local mods, which a launcher can't download).

Compared with GameHub's old backend: farm listings, fake-count networks, duplicates and
excluded names are already left out (server_current), players are the honest count, and
servers below FEED_MIN_TRUST are left out instead of flagged. `dlcs` follows GameHub: Sakhal
servers need frostline and Nasdara servers badlands (MAP_DLC), plus any DLC the mod list marks.

Regions use GameHub's eight codes. IPinfo Lite gives the country only, so the United
States, Canada and Mexico are split into us-east / us-west by the scanner's round-trip time
from the VPS (an estimate; FEED_US_WEST_RTT_MS).
"""
from __future__ import annotations

import datetime as dt
import os
import re

from . import busy, discord_invites, restarts, wipe_next

FEED_MIN_TRUST = int(os.environ.get("FEED_MIN_TRUST", "50"))
FEED_US_WEST_RTT_MS = int(os.environ.get("FEED_US_WEST_RTT_MS", "125"))
REGIONS = ("eu", "us-east", "us-west", "ru", "asia", "oce", "sa", "af")

_RU = set("RU BY KZ AM AZ GE KG MD TJ TM UZ MN".split())
_OCE = set("AU NZ FJ PG NC PF GU".split())
_SA = set("BR AR CL CO PE VE EC BO PY UY GY SR GF FK "
          "GT HN SV NI CR PA CU DO HT JM TT BZ PR".split())
_NA = set("US CA MX".split())
_AF = set("ZA EG MA DZ TN LY NG KE GH ET TZ UG SN CI CM AO MZ ZW ZM NA BW MU RE SD RW MG".split())
_ASIA = set("JP KR KP CN HK MO TW SG MY TH VN PH ID IN PK BD LK NP KH LA MM BN "
            "AE SA QA KW BH OM IL JO LB IQ IR SY YE AF".split())


# DLC a map needs, as GameHub's launcher names it (Livonia/enoch is not flagged there either).
MAP_DLC = {"sakhal": "frostline", "nasdara": "badlands"}


def dlcs_for(map_raw: str | None, flagged: list[str] | None) -> list[str]:
    """DLC from the map, plus any the server's mod list marks as DLC."""
    out = set(flagged or [])
    dlc = MAP_DLC.get((map_raw or "").lower())
    if dlc:
        out.add(dlc)
    return sorted(out)


def region(country: str | None, rtt_ms: int | None) -> str:
    c = (country or "").upper()
    if c in _NA:
        return "us-west" if rtt_ms is not None and rtt_ms >= FEED_US_WEST_RTT_MS else "us-east"
    for code, members in (("ru", _RU), ("oce", _OCE), ("sa", _SA), ("af", _AF), ("asia", _ASIA)):
        if c in members:
            return code
    return "eu"   # Europe, Turkey and anything unknown


def _ms(t: dt.datetime | None) -> int | None:
    return int(t.timestamp() * 1000) if t else None


def discord_out(r: dict) -> dict | None:
    """{code, name, members, online} for the server's Discord invite (discord_invites.py).

    Not looked up yet: the code from a discord.gg link, name null. A dead invite, or a dsc.gg
    short link not resolved yet: null (a launcher can't open it)."""
    status = r.get("discord_status")
    if not r.get("discord") or status == "invalid":
        return None
    code = r.get("discord_code") or discord_invites.code_of(r["discord"])
    if not code:
        return None
    out = {"code": code, "name": r.get("discord_name") if status == "ok" else None}
    if status == "ok" and r.get("discord_members") is not None:
        out.update(members=r["discord_members"], online=r.get("discord_online"))
    return out


SERVERS_SQL = """
SELECT c.server_id, host(c.ip) AS ip, c.game_port, c.query_port, c.name, c.map_raw, c.map, c.players,
       c.max_players, c.queue, c.version, c.perspective, c.game_time, c.battleye, c.modded, c.mod_ids,
       c.mods_checked_at, c.mods_changed_at, c.password, c.country, c.discord, c.dlcs, c.last_populated,
       c.trust_score, c.official, c.rtt_ms, c.restart_every_min, c.restart_at_min, c.wipe_date,
       c.mods_outdated, c.typical_players,
       d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
       d.online AS discord_online, d.status AS discord_status
FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
WHERE c.trust_score IS NULL OR c.trust_score >= %(min_trust)s
ORDER BY c.players DESC NULLS LAST, c.server_id
"""

MODS_SQL = """
SELECT workshop_id, coalesce(title, name_on_servers) AS name, file_size, updated_at, status
FROM mods WHERE workshop_id = ANY(%(ids)s)
"""


def server_out(r: dict, now: dt.datetime | None = None) -> dict:
    mod_ids = r["mod_ids"]
    modded = bool(r["modded"]) or bool(mod_ids)
    out = {
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "queryPort": r["query_port"],
        "name": r["name"],
        "map": r["map_raw"] or (r["map"] or "").lower(),
        "players": r["players"] or 0,
        "maxPlayers": r["max_players"] or 0,
        "queue": r["queue"] or 0,
        "version": r["version"],
        "perspective": (r["perspective"] or "").upper() or None,
        "gameTime": r["game_time"],
        "battlEye": bool(r["battleye"]),
        "modded": modded,
        "modIds": [str(m) for m in mod_ids] if mod_ids else [],
        "modsCheckedAt": _ms(r["mods_checked_at"]),
        "modsIncomplete": modded and mod_ids is None,
        "passwordProtected": bool(r["password"]),
        "region": region(r["country"], r["rtt_ms"]),
        "discord": discord_out(r),
        "lastPopulated": _ms(r["last_populated"]),
        # LauncherDB extras
        "id": r["server_id"],
        "trust": r["trust_score"],
        "official": r["official"],
        "country": r["country"],
        "modsChangedAt": _ms(r["mods_changed_at"]),
        "restartEveryMin": r["restart_every_min"],
        "nextRestartAt": _ms(restarts.next_restart(r["restart_every_min"], r["restart_at_min"], now))
        if r["restart_every_min"] and r.get("restart_at_min") is not None and now else None,
        "wipeDate": r["wipe_date"].isoformat() if r["wipe_date"] else None,
    }
    if r.get("typical_players"):   # 12 values, 2-hour slots of the day in UTC (busy.py)
        out["typicalPlayers"] = r["typical_players"]
        out["busiestHourUtc"] = busy.busiest_hour_utc(r["typical_players"])
    if r["mods_outdated"]:   # older than the Workshop's version: players may not be able to join
        out["modsOutdated"] = [str(m) for m in r["mods_outdated"]]
    dlcs = dlcs_for(out["map"], r["dlcs"])
    if dlcs:
        out["dlcs"] = dlcs
    return out


def build(servers: list[dict], mods: list[dict], now: dt.datetime, attribution: dict) -> dict:
    names, sizes, updated, status = {}, {}, {}, {}
    for m in mods:
        k = str(m["workshop_id"])
        if m["name"]:
            names[k] = m["name"]
        if m["file_size"]:
            sizes[k] = m["file_size"]
        if m["updated_at"]:
            updated[k] = int(m["updated_at"].timestamp())
        if m["status"] and m["status"] != "public":
            status[k] = m["status"]
    return {
        "generatedAt": _ms(now),
        "servers": [server_out(r, now) for r in servers],
        "modNames": names,
        "modSizes": sizes,
        "modUpdated": updated,
        "modStatus": status,
        "source": "LauncherDB",
        "attribution": attribution,
    }


# ---------------------------------------------------------------- SCUM (GameHub, Dec 2026)
# SCUM servers come from SCUM's own master list (scum_master.py), not Steam: no queries, no
# mods, no player lists. The address is the one the master list gives, which is what SCUM's own
# browser joins. Play style comes from the name (pvp / pve / pvp-pve), as the master record's
# play-style number isn't documented; the password lock is one of its flags.

SCUM_SQL = """
SELECT c.server_id, host(c.ip) AS ip, c.game_port, c.query_port, c.name, c.players, c.max_players,
       c.version, coalesce(c.game_time, nullif(c.settings->>'time', '')) AS game_time, c.country,
       c.password, c.official, c.tags, c.trust_score, c.wipe_date, c.restart_every_min, c.rtt_ms, c.last_populated,
       c.typical_players, c.discord,
       d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
       d.online AS discord_online, d.status AS discord_status
FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
WHERE (c.online OR c.players > 0) AND (c.trust_score IS NULL OR c.trust_score >= %(min_trust)s)
ORDER BY c.players DESC NULLS LAST, c.server_id
"""

SCUM_PLAYSTYLES = ("pvp-pve", "pvp", "pve")


def scum_out(r: dict) -> dict:
    tags = r["tags"] or []
    out = {
        "id": r["server_id"],
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "name": r["name"],
        "players": r["players"] or 0,
        "maxPlayers": r["max_players"] or 0,
        "version": r["version"],
        "country": r["country"],
        "region": region(r["country"], r["rtt_ms"]),
        "passwordProtected": r["password"],
        "official": r["official"],
        "playstyle": next((p for p in SCUM_PLAYSTYLES if p in tags), None),
        "gameTime": r["game_time"],
        "trust": r["trust_score"],
        "wipeDate": r["wipe_date"].isoformat() if r["wipe_date"] else None,
        "restartEveryMin": r["restart_every_min"],
        "discord": discord_out(r),
        "lastPopulated": _ms(r["last_populated"]),
        "tags": [t for t in tags if not t.startswith("playstyle:")],
    }
    if r.get("typical_players"):
        out["typicalPlayers"] = r["typical_players"]
        out["busiestHourUtc"] = busy.busiest_hour_utc(r["typical_players"])
    return out


def build_scum(servers: list[dict], now: dt.datetime, attribution: dict) -> dict:
    return {"game": "scum", "generatedAt": _ms(now), "servers": [scum_out(r) for r in servers],
            "source": "LauncherDB", "attribution": attribution}


# Project Zomboid: public dedicated servers only (hidden and player-hosted listings never reach
# the database, scan.py). Mod names and the description stay out to keep the feed small: a
# launcher reads them live from the server (A2S_RULES) when someone opens the details.
PZ_SQL = """
SELECT c.server_id, host(c.ip) AS ip, c.game_port, c.query_port, c.name, c.map, c.players, c.max_players,
       c.version, c.country, c.password, c.tags, c.trust_score, c.wipe_date, c.restart_every_min, c.rtt_ms,
       c.last_populated, c.typical_players, c.discord, c.settings->>'modCount' AS mod_count,
       d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
       d.online AS discord_online, d.status AS discord_status
FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
WHERE (c.online OR c.players > 0) AND (c.trust_score IS NULL OR c.trust_score >= %(min_trust)s)
ORDER BY c.players DESC NULLS LAST, c.server_id
"""


def _either(tags: list[str], yes: str, no: str) -> bool | None:
    return True if yes in tags else False if no in tags else None


def pz_out(r: dict) -> dict:
    tags = r["tags"] or []
    known = any(t in tags for t in ("pvp", "pve"))   # keywords were read, so a missing tag means "no"
    mc = r.get("mod_count")
    out = {
        "id": r["server_id"],
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "queryPort": r["query_port"],
        "name": r["name"],
        "map": r["map"],
        "players": r["players"] or 0,
        "maxPlayers": r["max_players"] or 0,
        "version": r["version"],
        "country": r["country"],
        "region": region(r["country"], r["rtt_ms"]),
        "passwordProtected": r["password"],
        "pvp": _either(tags, "pvp", "pve"),
        "modded": _either(tags, "modded", "vanilla"),
        "whitelist": True if "whitelist" in tags else (False if known else None),
        "modCount": int(mc) if mc and str(mc).isdigit() else None,
        "trust": r["trust_score"],
        "wipeDate": r["wipe_date"].isoformat() if r["wipe_date"] else None,
        "restartEveryMin": r["restart_every_min"],
        "discord": discord_out(r),
        "lastPopulated": _ms(r["last_populated"]),
        "tags": tags,
    }
    if r.get("typical_players"):
        out["typicalPlayers"] = r["typical_players"]
        out["busiestHourUtc"] = busy.busiest_hour_utc(r["typical_players"])
    return out


def build_pz(servers: list[dict], now: dt.datetime, attribution: dict) -> dict:
    return {"game": "pz", "generatedAt": _ms(now), "servers": [pz_out(r) for r in servers],
            "source": "LauncherDB", "attribution": attribution}


# ARK: Survival Ascended: official servers and Nitrado-hosted community servers (asa.py).
# Launchers can't query ARK servers by address (they're on Epic Online Services), so the feed
# carries everything the lists give, mod IDs (CurseForge) included.
ASA_SQL = """
SELECT c.server_id, host(c.ip) AS ip, c.game_port, c.query_port, c.name, c.map, c.players, c.max_players,
       c.version, c.country, c.password, c.official, c.tags, c.trust_score, c.rtt_ms, c.last_populated,
       c.typical_players, c.discord, c.settings->>'platforms' AS platforms, c.settings->>'cluster' AS cluster,
       c.settings->>'day' AS day, c.settings->>'mod_ids' AS mod_ids, c.settings->>'pve' AS pve,
       c.settings->>'battleye' AS battleye,
       d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
       d.online AS discord_online, d.status AS discord_status
FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
WHERE (c.online OR c.players > 0) AND (c.trust_score IS NULL OR c.trust_score >= %(min_trust)s)
ORDER BY c.players DESC NULLS LAST, c.server_id
"""


def _bit(v) -> bool | None:
    return True if v == "1" else False if v == "0" else None


def asa_out(r: dict) -> dict:
    mods = [m for m in (r.get("mod_ids") or "").split(",") if m]
    day = r.get("day")
    out = {
        "id": r["server_id"],
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "name": r["name"],
        "map": r["map"],
        "players": r["players"] or 0,
        "maxPlayers": r["max_players"] or 0,
        "version": r["version"],
        "country": r["country"],
        "region": region(r["country"], r["rtt_ms"]),
        "official": bool(r["official"]),
        "pve": _bit(r.get("pve")),
        "passwordProtected": r["password"],
        "battleye": _bit(r.get("battleye")),
        "platforms": [p for p in (r.get("platforms") or "").split("+") if p],
        "clusterId": r.get("cluster") or None,
        "day": int(day) if day and day.isdigit() else None,
        "modIds": mods,
        "trust": r["trust_score"],
        "discord": discord_out(r),
        "lastPopulated": _ms(r["last_populated"]),
        "tags": r["tags"] or [],
    }
    if r.get("typical_players"):
        out["typicalPlayers"] = r["typical_players"]
        out["busiestHourUtc"] = busy.busiest_hour_utc(r["typical_players"])
    return out


def build_asa(servers: list[dict], now: dt.datetime, attribution: dict) -> dict:
    return {"game": "asa", "generatedAt": _ms(now), "servers": [asa_out(r) for r in servers],
            "source": "LauncherDB", "attribution": attribution}


# Rust: the common fields, plus a "rust" object with exactly the fields GameHub's own tag reader
# makes (RustServerInfo in packages/games/src/rust.ts), so its Rust page can use the feed as is.
_COMMON = """c.server_id, host(c.ip) AS ip, c.game_port, c.query_port, c.name, c.map, c.players, c.max_players,
       c.queue, c.version, c.country, c.password, c.official, c.tags, c.trust_score, c.wipe_date, c.wiped_at,
       c.next_wipe_at, c.next_wipe_from,
       c.restart_every_min, c.restart_at_min, c.rtt_ms, c.last_populated, c.typical_players, c.discord,
       c.settings IS NOT NULL AS has_settings,
       d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
       d.online AS discord_online, d.status AS discord_status
FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
WHERE (c.online OR c.players > 0) AND (c.trust_score IS NULL OR c.trust_score >= %(min_trust)s)
ORDER BY c.players DESC NULLS LAST, c.server_id"""
RUST_SQL = "SELECT " + _COMMON
SDTD_SQL = "SELECT c.list_info, " + _COMMON

RUST_CYCLES = ("weekly", "biweekly", "monthly")
RUST_MODES = ("vanilla", "pve", "hardcore", "softcore", "roleplay", "creative", "modded", "premium")
RUST_REGIONS = ("NA", "SA", "EU", "WA", "EA", "OC", "AF")
_RATE = re.compile(r"(?:^|[^\w.])(\d{1,4}(?:\.\d)?)\s*x(?![a-z])|(?:^|\W)x\s?(\d{1,4})(?!\d)", re.I)


def gather_rate(name: str | None) -> float | None:
    """'2x', 'x10' or '1.5x' in a server name, read the way GameHub does."""
    m = _RATE.search(name or "")
    if not m:
        return None
    v = float(m.group(1) or m.group(2))
    return None if not 0 < v <= 10000 else int(v) if v == int(v) else v


def _tag_value(tags: list[str], prefix: str) -> str | None:
    return next((t[len(prefix):] for t in tags if t.startswith(prefix)), None)


def _common_out(r: dict, now: dt.datetime | None) -> dict:
    out = {
        "id": r["server_id"],
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "queryPort": r["query_port"],
        "name": r["name"],
        "map": r["map"],
        "players": r["players"] or 0,
        "maxPlayers": r["max_players"] or 0,
        "version": r["version"],
        "country": r["country"],
        "region": region(r["country"], r["rtt_ms"]),
        "passwordProtected": r["password"],
        "trust": r["trust_score"],
        "wipeDate": r["wipe_date"].isoformat() if r["wipe_date"] else None,
        "restartEveryMin": r["restart_every_min"],
        "nextRestartAt": _ms(restarts.next_restart(r["restart_every_min"], r["restart_at_min"], now))
        if r["restart_every_min"] and r["restart_at_min"] is not None and now else None,
        "discord": discord_out(r),
        "lastPopulated": _ms(r["last_populated"]),
        "tags": r["tags"] or [],
    }
    if r.get("typical_players"):
        out["typicalPlayers"] = r["typical_players"]
        out["busiestHourUtc"] = busy.busiest_hour_utc(r["typical_players"])
    return out


def rust_out(r: dict, now: dt.datetime | None = None) -> dict:
    tags = r["tags"] or []
    mode = _tag_value(tags, "gm:")
    modes = [m for m in RUST_MODES if m in tags or (m == mode and m in ("softcore", "hardcore"))]
    team = _tag_value(tags, "team:")
    nxt = r.get("next_wipe_at")
    if nxt and (r.get("next_wipe_from") not in wipe_next.SHOWN or now and nxt <= now):
        nxt = None
    return _common_out(r, now) | {
        "official": bool(r["official"]),
        "queue": r["queue"] or 0,
        "rust": {
            "lastWipe": _ms(r["wiped_at"]),
            "nextWipe": _ms(nxt),               # an estimate (wipe_next.py)
            "nextWipeFrom": r.get("next_wipe_from") if nxt else None,
            "wipeCycle": next((c for c in RUST_CYCLES if c in tags), None),
            "teamLimit": int(team) if team and team.isdigit() else None,
            "gatherRate": gather_rate(r["name"]) or (1 if "vanilla" in modes else None),
            "modes": modes,
            "region": next((x for x in RUST_REGIONS if x in tags), None),
            "queue": r["queue"] or 0,
        },
    }


def build_rust(servers: list[dict], now: dt.datetime, attribution: dict) -> dict:
    return {"game": "rust", "generatedAt": _ms(now), "servers": [rust_out(r, now) for r in servers],
            "source": "LauncherDB", "attribution": attribution}


def sdtd_out(r: dict, now: dt.datetime | None = None) -> dict:
    """7 Days to Die: its settings come from the server's rules (sdtd.py); null when it never sent any."""
    tags = r["tags"] or []
    diff = _tag_value(tags, "difficulty:")

    def flag(t: str) -> bool | None:
        return True if t in tags else False if r["has_settings"] else None
    return _common_out(r, now) | {
        "difficulty": int(diff) if diff and diff.lstrip("-").isdigit() else None,
        "pvpMode": _tag_value(tags, "pvp:"),
        "language": _tag_value(tags, "language:"),
        "eac": flag("eac"),
        "crossplay": flag("crossplay"),
        "modded": flag("modded"),
    } | ({"sevenDays": r["list_info"]} if r.get("list_info") else {})   # GameHub's SevenDaysServerInfo


def build_sdtd(servers: list[dict], now: dt.datetime, attribution: dict) -> dict:
    return {"game": "7dtd", "generatedAt": _ms(now), "servers": [sdtd_out(r, now) for r in servers],
            "source": "LauncherDB", "attribution": attribution}
