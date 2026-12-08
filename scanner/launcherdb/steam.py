"""Steam Web API calls: server list, Workshop details, current player count."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from . import config

log = logging.getLogger(__name__)

API = "https://api.steampowered.com"

# Maps used to split the server list when one request hits the size limit.
SPLIT_MAPS = [
    "chernarusplus", "enoch", "sakhal", "deerisle", "namalsk", "banov",
    "esseker", "takistanplus", "pnw", "alteria", "rostow", "melkart",
]


@dataclass
class ListedServer:
    ip: str
    query_port: int
    game_port: int | None
    steam_id: str | None
    name: str
    map: str
    version: str
    players: int
    max_players: int
    gametype: str  # comma-separated tags (DayZ puts 1PP/3PP flags, etc. here)
    password: bool | None = None


def _parse_server(s: dict) -> ListedServer | None:
    addr = s.get("addr", "")
    if ":" not in addr:
        return None
    ip, port = addr.rsplit(":", 1)
    try:
        query_port = int(port)
    except ValueError:
        return None
    return ListedServer(
        ip=ip,
        query_port=query_port,
        game_port=s.get("gameport"),
        steam_id=str(s["steamid"]) if s.get("steamid") else None,
        name=s.get("name", ""),
        map=(s.get("map") or "").lower(),
        version=s.get("version", ""),
        players=int(s.get("players") or 0),
        max_players=int(s.get("max_players") or 0),
        gametype=s.get("gametype", ""),
    )


async def _get_list(client: httpx.AsyncClient, filter_: str) -> list[dict]:
    r = await client.get(
        f"{API}/IGameServersService/GetServerList/v1/",
        params={"key": config.STEAM_API_KEY, "filter": filter_, "limit": config.STEAM_LIST_LIMIT},
        timeout=120,
    )
    r.raise_for_status()
    return r.json().get("response", {}).get("servers", []) or []


# Yes/no filters used to split a request further when it is still capped.
SPLIT_FLAGS = ["noplayers", "password", "secure", "dedicated"]


def _capped(n: int) -> bool:
    # Steam stops at ~10,000 per request whatever `limit` says (it returned 9,999).
    return n >= min(config.STEAM_LIST_LIMIT, 10000) - 1


async def _get_all(client: httpx.AsyncClient, filter_: str, flags: list[str]) -> list[dict]:
    servers = await _get_list(client, filter_)
    log.info("  filter %s -> %d servers", filter_, len(servers))
    if not _capped(len(servers)):
        return servers
    if not flags:
        log.warning("Filter %r still capped at %d; some servers may be missing", filter_, len(servers))
        return servers
    flag, rest = flags[0], flags[1:]
    log.info("Filter %r capped; splitting on %s", filter_, flag)
    return (await _get_all(client, f"{filter_}\\{flag}\\1", rest)
            + await _get_all(client, f"{filter_}\\nor\\1\\{flag}\\1", rest))


async def get_server_list(client: httpx.AsyncClient) -> list[ListedServer]:
    """Every DayZ server Steam knows about. Requests are split by map, then by yes/no
    filters, until none hits Steam's per-request cap."""
    base = f"\\appid\\{config.DAYZ_APP_ID}"
    servers = await _get_list(client, base)
    log.info("  filter %s -> %d servers", base, len(servers))
    if _capped(len(servers)):
        log.info("Server list capped at %d; splitting by map", len(servers))
        servers = []
        for m in SPLIT_MAPS:
            servers += await _get_all(client, f"{base}\\map\\{m}", SPLIT_FLAGS)
        nor = f"\\nor\\{len(SPLIT_MAPS)}" + "".join(f"\\map\\{m}" for m in SPLIT_MAPS)
        servers += await _get_all(client, base + nor, SPLIT_FLAGS)

    log.info("Server list requests returned %d entries before de-duplication", len(servers))
    seen = set()
    out = []
    for s in servers:
        parsed = _parse_server(s)
        if not parsed:
            continue
        key = (parsed.ip, parsed.query_port)
        if key in seen:
            continue
        seen.add(key)
        out.append(parsed)
    return out


async def get_current_players(client: httpx.AsyncClient) -> int | None:
    try:
        r = await client.get(
            f"{API}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/",
            params={"appid": config.DAYZ_APP_ID}, timeout=30,
        )
        r.raise_for_status()
        return r.json().get("response", {}).get("player_count")
    except Exception as e:  # noqa: BLE001
        log.warning("Could not get Steam player count: %s", e)
        return None


@dataclass
class WorkshopItem:
    workshop_id: int
    status: str
    title: str | None = None
    author_steam_id: str | None = None
    tags: list[str] | None = None
    file_size: int | None = None
    created_at: int | None = None
    updated_at: int | None = None
    subscribers: int | None = None
    lifetime_subscribers: int | None = None
    favourites: int | None = None
    views: int | None = None
    requires: list[int] | None = None


def _parse_workshop(d: dict) -> WorkshopItem:
    wid = int(d.get("publishedfileid", 0))
    if d.get("result") != 1:
        return WorkshopItem(wid, status="removed")
    status = "banned" if d.get("banned") else ("public" if d.get("visibility", 0) == 0 else "hidden")
    return WorkshopItem(
        workshop_id=wid,
        status=status,
        title=d.get("title"),
        author_steam_id=str(d["creator"]) if d.get("creator") else None,
        tags=[t.get("tag") or t.get("display_name") for t in d.get("tags", []) if t],
        file_size=int(d["file_size"]) if d.get("file_size") else None,
        created_at=d.get("time_created"),
        updated_at=d.get("time_updated"),
        subscribers=d.get("subscriptions"),
        lifetime_subscribers=d.get("lifetime_subscriptions"),
        favourites=d.get("favorited"),
        views=d.get("views"),
        requires=[int(c["publishedfileid"]) for c in d.get("children", []) if c.get("publishedfileid")],
    )


async def get_workshop_details(client: httpx.AsyncClient, ids: list[int]) -> list[WorkshopItem]:
    out: list[WorkshopItem] = []
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        params = {"key": config.STEAM_API_KEY, "includechildren": "true", "includetags": "true"}
        for n, wid in enumerate(batch):
            params[f"publishedfileids[{n}]"] = str(wid)
        try:
            r = await client.get(f"{API}/IPublishedFileService/GetDetails/v1/", params=params, timeout=60)
            r.raise_for_status()
            details = r.json().get("response", {}).get("publishedfiledetails", []) or []
            out += [_parse_workshop(d) for d in details]
        except Exception as e:  # noqa: BLE001
            log.warning("Workshop batch %d failed: %s", i // 100, e)
    return out
