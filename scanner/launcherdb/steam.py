"""Steam Web API calls: server list, Workshop details, current player count."""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass

import httpx

from . import config

log = logging.getLogger(__name__)

API = "https://api.steampowered.com"

# Maps used to split the server list when one request hits the size limit (DayZ).
SPLIT_MAPS = [
    "chernarusplus", "enoch", "sakhal", "deerisle", "namalsk", "nasdara", "banov",
    "esseker", "takistanplus", "pnw", "alteria", "rostow", "melkart", "nhchernobyl",
    "pripyat", "exclusionzone",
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


# Two-way splits tried, in order, on a request that is still capped. Each pair selects
# two halves that together should cover the capped request. A split is only used if the
# halves really do: some filters (Steam ignores \password\1, for one) make both halves
# come back empty, and splitting on them used to throw away the whole capped result.
SPLITS = [
    ("\\noplayers\\1", "\\nor\\1\\noplayers\\1"),
    ("\\password\\0", "\\nor\\1\\password\\0"),
    ("\\secure\\1", "\\nor\\1\\secure\\1"),
    ("\\linux\\1", "\\nor\\1\\linux\\1"),
    ("\\gametype\\no3rd", "\\nor\\1\\gametype\\no3rd"),
    ("\\gametype\\privHive", "\\nor\\1\\gametype\\privHive"),
    ("\\gametype\\shard", "\\nor\\1\\gametype\\shard"),
    ("\\gametype\\external", "\\nor\\1\\gametype\\external"),
    ("\\dedicated\\1", "\\nor\\1\\dedicated\\1"),
]

# Rust: no map split (most servers run "Procedural Map"); regions and frameworks instead.
# Splits that don't divide or don't cover the request are skipped by _Lister.expand.
RUST_SPLITS = [
    ("\\noplayers\\1", "\\nor\\1\\noplayers\\1"),
    ("\\password\\0", "\\nor\\1\\password\\0"),
    ("\\secure\\1", "\\nor\\1\\secure\\1"),
    ("\\gametype\\EU", "\\nor\\1\\gametype\\EU"),
    ("\\gametype\\NA", "\\nor\\1\\gametype\\NA"),
    ("\\gametype\\ptrak", "\\nor\\1\\gametype\\ptrak"),
    ("\\gametype\\stok", "\\nor\\1\\gametype\\stok"),
    ("\\linux\\1", "\\nor\\1\\linux\\1"),
    ("\\dedicated\\1", "\\nor\\1\\dedicated\\1"),
]


# 7 Days to Die: the built-in world and the common pre-generated ones first.
SDTD_SPLIT_MAPS = ["Navezgane", "Pregen06k01", "Pregen06k02", "Pregen08k01", "Pregen08k02",
                   "Pregen10k01", "Pregen10k02", "Pregen04k01"]
GENERIC_SPLITS = [
    ("\\noplayers\\1", "\\nor\\1\\noplayers\\1"),
    ("\\password\\0", "\\nor\\1\\password\\0"),
    ("\\secure\\1", "\\nor\\1\\secure\\1"),
    ("\\linux\\1", "\\nor\\1\\linux\\1"),
    ("\\dedicated\\1", "\\nor\\1\\dedicated\\1"),
]


def _plan() -> tuple[list[str], list[tuple[str, str]]]:
    """(maps to split on first, yes/no splits) for this game."""
    if config.IS_DAYZ:
        return SPLIT_MAPS, SPLITS
    if config.IS_SDTD:
        return SDTD_SPLIT_MAPS, GENERIC_SPLITS
    if config.IS_RUST:
        return [], RUST_SPLITS
    return [], GENERIC_SPLITS


CAP_SHARE = 0.98   # a reply this close to the limit is treated as cut off


def _capped(n: int) -> bool:
    # Steam stops at ~10,000 per request whatever `limit` says, and the cut-off point
    # wobbles: it has returned 10,000, 9,999 and 9,998 (18 Dec, which hid 8,000 DayZ
    # servers). Anything within 2% of the limit gets split.
    return n >= int(min(config.STEAM_LIST_LIMIT, 10000) * CAP_SHARE)


def _describe(rows: list[dict]) -> str:
    """Short summary of a capped response, to tell spam hosts from an ignored filter."""
    ips = Counter(r.get("addr", "").rsplit(":", 1)[0] for r in rows)
    maps = Counter((r.get("map") or "").lower() for r in rows)
    top_ip, top_ip_n = ips.most_common(1)[0] if ips else ("-", 0)
    return (f"{len(ips)} distinct IPs (busiest {top_ip}: {top_ip_n}), "
            f"maps {dict(maps.most_common(3))}")


class _Lister:
    """Runs list requests with a request budget, splitting capped ones."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.requests = 0
        self.out_of_budget = False

    async def fetch(self, filter_: str) -> list[dict] | None:
        if self.requests >= config.STEAM_LIST_MAX_REQUESTS:
            if not self.out_of_budget:
                log.warning("Server list request budget (%d) used up; some servers may be missing",
                            config.STEAM_LIST_MAX_REQUESTS)
            self.out_of_budget = True
            return None
        self.requests += 1
        rows = await _get_list(self.client, filter_)
        log.info("  filter %s -> %d servers", filter_, len(rows))
        return rows

    async def expand(self, filter_: str, rows: list[dict], splits: list[tuple[str, str]]) -> list[dict]:
        """All servers matching filter_, given its (possibly capped) first response.
        The capped response itself is always kept; splits only add to it."""
        if not _capped(len(rows)):
            return rows
        log.info("Filter %r capped: %s", filter_, _describe(rows))
        for i, (a, b) in enumerate(splits):
            ra = await self.fetch(filter_ + a)
            rb = await self.fetch(filter_ + b) if ra is not None else None
            if ra is None or rb is None:
                break
            if len(ra) + len(rb) < len(rows):
                log.info("Split %s on %r is broken (%d + %d < %d); trying the next one",
                         a, filter_, len(ra), len(rb), len(rows))
                continue
            if not ra or not rb:
                log.info("Split %s does not divide %r; trying the next one", a, filter_)
                continue
            rest = splits[i + 1:]
            return (rows
                    + await self.expand(filter_ + a, ra, rest)
                    + await self.expand(filter_ + b, rb, rest))
        log.warning("Filter %r still capped at %d after all splits; adding one server per IP",
                    filter_, len(rows))
        extra = await self.fetch(filter_ + "\\collapse_addr_hash\\1")
        return rows + (extra or [])


async def get_server_list(client: httpx.AsyncClient) -> list[ListedServer]:
    """Every server of this game Steam knows about. Requests are split by map (DayZ), then
    by yes/no filters, until none hits Steam's per-request cap. SCUM isn't on Steam's list:
    its servers come from its own master list (scum_master.py)."""
    if config.IS_SCUM:
        from . import scum_master
        return await scum_master.listed()
    if config.IS_ASA:   # Wildcard's official and Nitrado lists (asa.py)
        from . import asa
        return await asa.listed(client)
    lister = _Lister(client)
    split_maps, splits = _plan()
    base = f"\\appid\\{config.APP_ID}"
    servers = await lister.fetch(base) or []
    if _capped(len(servers)) and not split_maps:
        servers = await lister.expand(base, servers, splits)
    elif _capped(len(servers)):
        log.info("Server list capped at %d; splitting by map", len(servers))
        for m in split_maps:
            f = f"{base}\\map\\{m}"
            rows = await lister.fetch(f)
            if rows is None:
                break
            servers += await lister.expand(f, rows, splits)
        nor = f"\\nor\\{len(split_maps)}" + "".join(f"\\map\\{m}" for m in split_maps)
        rows = await lister.fetch(base + nor)
        if rows is not None:
            servers += await lister.expand(base + nor, rows, splits)

    log.info("Server list: %d requests returned %d entries before de-duplication",
             lister.requests, len(servers))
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
    log.info("Server list: %d unique servers", len(out))
    return out


async def get_current_players(client: httpx.AsyncClient) -> int | None:
    try:
        r = await client.get(
            f"{API}/ISteamUserStats/GetNumberOfCurrentPlayers/v1/",
            params={"appid": config.APP_ID}, timeout=30,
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
    preview_url: str | None = None
    short_description: str | None = None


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
        preview_url=d.get("preview_url") or None,
        short_description=(d.get("short_description") or d.get("file_description") or "")[:500] or None,
    )


async def get_workshop_details(client: httpx.AsyncClient, ids: list[int]) -> list[WorkshopItem]:
    out: list[WorkshopItem] = []
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        params = {"key": config.STEAM_API_KEY, "includechildren": "true", "includetags": "true",
                  "short_description": "true"}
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
