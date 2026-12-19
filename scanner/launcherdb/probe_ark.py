"""One-off look at ARK: Survival Ascended, to decide whether to add it (Dec 2026).

ASA servers aren't on Steam's server list (they register with Epic Online Services), but
Wildcard publishes two JSON lists on its own CDN, which the game uses: every official server,
and unofficial servers hosted at Nitrado. This reads both twice, a few minutes apart, and logs
one line, LAUNCHERDB_PROBE_ARK_SURVIVAL_ASCENDED: size and caching of each file, servers and
players, maps, PvE/PvP, passwords, platforms, mods, builds, clusters, how many entries changed
between the two reads, and BattleMetrics' own ASA totals for comparison (owner-only log; never
used in a public endpoint). Run once by the DayZ scanner after start-up; nothing is stored
except the summary in meta.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter

import httpx

from . import config, db

log = logging.getLogger(__name__)

LISTS = {
    "official": "https://cdn2.arkdedicated.com/servers/asa/officialserverlist.json",
    "unofficial": "https://cdn2.arkdedicated.com/servers/asa/unofficialserverlist.json",
}
BM_GAME = "https://api.battlemetrics.com/games/arksa"
SECOND_READ_AFTER = 240   # seconds
META_KEY = "probe_asa_done"


def _int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _flag(v) -> bool | None:
    if v in (True, 1, "1", "true", "True"):
        return True
    if v in (False, 0, "0", "false", "False"):
        return False
    return None


def _mods(v) -> list[str]:
    if isinstance(v, list):
        return [str(m) for m in v if str(m).strip()]
    return [m.strip() for m in str(v or "").replace(";", ",").split(",") if m.strip()]


def _top(c: Counter, n: int = 12) -> list:
    return [[k, v] for k, v in c.most_common(n)]


def _key(s: dict) -> str:
    return f"{s.get('IP')}:{s.get('Port')}"


def summarise(servers: list[dict]) -> dict:
    players = [_int(s.get("NumPlayers")) for s in servers]
    mods = [_mods(s.get("ModIDs")) for s in servers]
    buckets = Counter("0" if p == 0 else "1-9" if p < 10 else "10-29" if p < 30 else "30-69" if p < 70
                      else "70+" for p in players)
    mod_ids = Counter(m for ms in mods for m in ms)
    return {
        "servers": len(servers),
        "ips": len({s.get("IP") for s in servers}),
        "with_players": sum(1 for p in players if p > 0),
        "players": sum(players),
        "max_players_sum": sum(_int(s.get("MaxPlayers")) for s in servers),
        "players_buckets": dict(buckets),
        "full": sum(1 for s, p in zip(servers, players) if p and p >= _int(s.get("MaxPlayers")) > 0),
        "maps": _top(Counter(s.get("MapName") for s in servers), 15),
        "maps_by_players": _top(Counter({m: sum(p for s, p in zip(servers, players) if s.get("MapName") == m)
                                         for m in {s.get("MapName") for s in servers}}), 10),
        "pve": dict(Counter(str(_flag(s.get("SessionIsPve"))) for s in servers)),
        "password": dict(Counter(str(_flag(s.get("HasPassword"))) for s in servers)),
        "battleye": dict(Counter(str(_flag(s.get("Battleye"))) for s in servers)),
        "platforms": _top(Counter(str(s.get("PlatformType")) for s in servers)),
        "game_modes": _top(Counter(str(s.get("GameMode")) for s in servers)),
        "builds": _top(Counter(f"{s.get('BuildId')}.{s.get('MinorBuildId')}" for s in servers), 6),
        "clusters": len({s.get("ClusterId") for s in servers if s.get("ClusterId")}),
        "with_mods": sum(1 for m in mods if m),
        "mod_ids_distinct": len(mod_ids),
        "mods_top": _top(mod_ids, 10),
        "fields": sorted({k for s in servers[:200] for k in s}),
        "example_names": [s.get("Name") or s.get("SessionName") for s in
                          sorted(servers, key=lambda s: -_int(s.get("NumPlayers")))[:8]],
        "last_updated_range": [min((s.get("LastUpdated") for s in servers if s.get("LastUpdated")), default=None),
                               max((s.get("LastUpdated") for s in servers if s.get("LastUpdated")), default=None)],
    }


def changes(a: list[dict], b: list[dict]) -> dict:
    ka, kb = {_key(s): s for s in a}, {_key(s): s for s in b}
    both = ka.keys() & kb.keys()
    return {"kept": len(both), "gone": len(ka.keys() - kb.keys()), "new": len(kb.keys() - ka.keys()),
            "players_changed": sum(1 for k in both if _int(ka[k].get("NumPlayers")) != _int(kb[k].get("NumPlayers"))),
            "last_updated_changed": sum(1 for k in both if ka[k].get("LastUpdated") != kb[k].get("LastUpdated"))}


async def _fetch(client: httpx.AsyncClient, url: str) -> tuple[list[dict], dict]:
    t = time.monotonic()
    r = await client.get(url, timeout=60, headers={"User-Agent": "LauncherDB (server stats)"})
    info = {"status": r.status_code, "seconds": round(time.monotonic() - t, 1),
            "bytes": len(r.content), "encoding": r.headers.get("content-encoding"),
            "cache_control": r.headers.get("cache-control"), "last_modified": r.headers.get("last-modified"),
            "age": r.headers.get("age")}
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict):   # in case it's wrapped
        data = next((v for v in data.values() if isinstance(v, list)), [])
    return [s for s in data if isinstance(s, dict)], info


async def _bm(client: httpx.AsyncClient) -> dict:
    headers = {"Authorization": f"Bearer {config.BM_TOKEN}"} if config.BM_TOKEN else {}
    try:
        r = await client.get(BM_GAME, timeout=30, headers=headers)
        a = r.json().get("data", {}).get("attributes", {}) if r.status_code == 200 else {}
        return {"status": r.status_code,
                **{k: v for k, v in a.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}


async def run(conn) -> dict:
    rep: dict = {"game": "ARK: Survival Ascended"}
    first: dict[str, list] = {}
    async with httpx.AsyncClient(follow_redirects=True) as client:
        for name, url in LISTS.items():
            try:
                servers, info = await _fetch(client, url)
                first[name] = servers
                rep[name] = {"http": info, **summarise(servers)}
            except Exception as e:  # noqa: BLE001
                rep[name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        rep["battlemetrics"] = await _bm(client)
        await asyncio.sleep(SECOND_READ_AFTER)
        for name, url in LISTS.items():
            if name in first:
                try:
                    servers, info = await _fetch(client, url)
                    rep[name]["second_read"] = {"after_s": SECOND_READ_AFTER, "http": info,
                                                **changes(first[name], servers)}
                except Exception as e:  # noqa: BLE001
                    rep[name]["second_read"] = {"error": type(e).__name__}
    all_servers = [s for v in first.values() for s in v]
    rep["combined"] = {"servers": len(all_servers), "players": sum(_int(s.get("NumPlayers")) for s in all_servers),
                       "overlap": len({_key(s) for s in first.get("official", [])}
                                      & {_key(s) for s in first.get("unofficial", [])})}
    log.info("LAUNCHERDB_PROBE_ARK_SURVIVAL_ASCENDED %s", json.dumps(rep, separators=(",", ":"), default=str))
    db.meta_set(conn, META_KEY, "1")
    conn.commit()
    return rep


def run_once() -> None:
    """Scheduler job: probe ASA unless done before. Never raises."""
    conn = db.connect()
    try:
        if db.meta_get(conn, META_KEY):
            return
        asyncio.run(run(conn))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("ARK probe failed")
    finally:
        conn.close()
