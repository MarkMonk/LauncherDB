"""One-off: how does Steam list Conan Exiles servers? (22 Dec 2026)

The first probe asked for app IDs 440900 (the game) and 443030 (the dedicated server) and found
two servers, while other sites track thousands. Owners report that servers of the Unreal Engine 5
version (May 2026) answer with app ID 3613780, or 0. This asks Steam's list by that ID, by game
folder, by name, by map, and by the addresses of well-known servers, then queries a sample.

Run once by the DayZ scanner after start-up (meta 'probe_conan2_done'). Read only: it logs one line
per part, LAUNCHERDB_PROBE_CONAN2, and stores nothing else.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from collections import Counter

import httpx

from . import a2s, db, probe, steam

log = logging.getLogger(__name__)

META_KEY = "probe_conan2_done"
FILTERS = {
    "app 3613780": "\\appid\\3613780", "app 440900": "\\appid\\440900", "app 443030": "\\appid\\443030",
    "folder conanexiles": "\\gamedir\\conanexiles", "folder ConanSandbox": "\\gamedir\\ConanSandbox",
    "map ConanSandbox": "\\map\\ConanSandbox", "name conan": "\\name_match\\*Conan*",
    "name g-portal official": "\\name_match\\Official server #*g-portal*",
}
# public addresses of well-known servers (their own sites and forum posts, server lists)
KNOWN = ["45.45.238.100", "141.94.98.239", "91.134.69.209", "5.189.129.190", "176.57.140.21",
         "216.245.176.207", "45.143.197.83", "151.244.99.4"]
SAMPLE = 150


def describe(rows: list[dict]) -> dict:
    top = probe._top      # noqa: SLF001 (same package)
    return {
        "servers": len(rows), "players": sum(int(r.get("players") or 0) for r in rows),
        "with_players": sum(1 for r in rows if r.get("players")),
        "appids": top(Counter(r.get("appid") for r in rows), 6),
        "gamedirs": top(Counter(r.get("gamedir") for r in rows), 6),
        "products": top(Counter(r.get("product") for r in rows), 6),
        "versions": top(Counter(r.get("version") for r in rows), 6),
        "maps": top(Counter(r.get("map") for r in rows), 6),
        "busiest": [[(r.get("name") or "")[:50], r.get("players"), r.get("max_players"), r.get("appid")]
                    for r in sorted(rows, key=lambda r: -int(r.get("players") or 0))[:5]],
    }


async def _get(client, filter_: str) -> list[dict] | str:
    try:
        return await steam._get_list(client, filter_)      # noqa: SLF001
    except httpx.HTTPStatusError as e:      # its text holds the request URL, API key included: status only
        return f"HTTP {e.response.status_code}"
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


def is_conan(r: dict) -> bool:
    text = " ".join(str(r.get(k) or "") for k in ("gamedir", "product", "map")).lower()
    return "conan" in text or r.get("appid") in (3613780, 440900, 443030)


async def run() -> dict:
    out: dict = {"filters": {}, "known": {}}
    found: dict[str, dict] = {}
    async with httpx.AsyncClient() as client:
        for name, f in FILTERS.items():
            rows = await _get(client, f)
            if isinstance(rows, str):
                out["filters"][name] = rows
                continue
            out["filters"][name] = describe(rows) | {"capped": steam._capped(len(rows))}   # noqa: SLF001
            found.update({r["addr"]: r for r in rows if r.get("addr") and is_conan(r)})
            await asyncio.sleep(1)
        for ip in KNOWN:
            rows = await _get(client, f"\\gameaddr\\{ip}")
            out["known"][ip] = rows if isinstance(rows, str) else [
                [r.get("addr"), r.get("gameport"), r.get("appid"), r.get("gamedir"), r.get("product"),
                 (r.get("name") or "")[:40], r.get("players"), r.get("map")] for r in rows[:6]]
            if not isinstance(rows, str):
                found.update({r["addr"]: r for r in rows if r.get("addr") and is_conan(r)})
            await asyncio.sleep(1)
    out["conan_total"] = describe(list(found.values()))
    listed = [s for s in map(steam._parse_server, found.values()) if s]       # noqa: SLF001
    busy = sorted((s for s in listed if s.players), key=lambda s: -s.players)[:SAMPLE]
    empty = [s for s in listed if not s.players]
    sample = busy + random.Random(1).sample(empty, min(50, len(empty)))
    sem = asyncio.Semaphore(15)
    answers = await asyncio.gather(*[probe._ask(s, sem) for s in sample])     # noqa: SLF001
    rep = probe.summarise(listed, answers)
    infos = [i for _s, i, _r in answers if isinstance(i, a2s.ServerInfo)]
    out["sample"] = rep["sample"] | {
        "game_ids": probe._top(Counter(i.game_id for i in infos), 6),         # noqa: SLF001
        "folders": probe._top(Counter(i.folder for i in infos), 6)}           # noqa: SLF001
    return out


def run_once() -> None:
    conn = db.connect()
    try:
        if db.meta_get(conn, META_KEY):
            return
        rep = asyncio.run(run())
        db.meta_set(conn, META_KEY, "1")
        for part, value in rep.items():      # one line per part keeps each line readable
            log.info("LAUNCHERDB_PROBE_CONAN2 %s %s", part, json.dumps(value, separators=(",", ":"), ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.error("Conan probe failed: %s", type(e).__name__)
    finally:
        conn.close()
