"""ARK: Survival Ascended: servers from Wildcard's own lists, tags from the list entries.

ASA servers aren't on Steam's server list and can't be queried by address (they register with
Epic Online Services). Wildcard publishes two JSON lists on its CDN, which the game uses:

- every official server (~3,000, refreshed every few minutes), and
- unofficial servers hosted at Nitrado (~47,000, refreshed every minute). Servers at other
  hosts and player-hosted ones are only in Epic's system, so they aren't covered: in Dec 2026
  the two lists held about a third of the players BattleMetrics counts.

Each entry carries name, players, slots, map, build, PvE, password, BattleEye, platforms,
cluster, in-game day and mod IDs (CurseForge), so there's nothing to query: like SCUM, a
check is just reading the lists (scan.py treats LIST_ONLY games that way).

Kept: every official server, and unofficial servers that are public or have players. Empty
password-protected rentals (~36,000 private Nitrado servers) are counted in the log and left
out. Wildcard's lists aren't fed by anyone who could flood them, so there's no farm split.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from collections import Counter
from dataclasses import dataclass, field

import httpx

from . import a2s, config, names, steam

log = logging.getLogger(__name__)

LISTS = {
    "official": "https://cdn2.arkdedicated.com/servers/asa/officialserverlist.json",
    "unofficial": "https://cdn2.arkdedicated.com/servers/asa/unofficialserverlist.json",
}
_CONSOLES = {"PS5", "XSX"}
_PCS = {"PC", "WINGDK"}   # Steam / Epic, and the Windows (Game Pass) build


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


def mod_ids(v) -> list[str]:
    if isinstance(v, list):
        return [str(m).strip() for m in v if str(m).strip()]
    return [m.strip() for m in str(v or "").replace(";", ",").split(",") if m.strip()]


def map_display(raw: str | None) -> str | None:
    """'TheIsland_WP' -> 'The Island', 'ScorchedEarth_WP' -> 'Scorched Earth'."""
    if not raw:
        return None
    s = re.sub(r"_WP$", "", raw.strip(), flags=re.I).replace("_", " ")
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    return " ".join(s.split()) or raw


def platforms(v) -> tuple[str, ...]:
    return tuple(sorted({p.strip().upper() for p in str(v or "").split("+") if p.strip()}))


def platform_tag(p: tuple[str, ...]) -> str | None:
    pc, console = bool(_PCS & set(p)), bool(_CONSOLES & set(p))
    return "crossplay" if pc and console else "pc-only" if pc else "console-only" if console else None


@dataclass
class Entry:
    ip: str
    port: int
    name: str
    map: str
    players: int
    max_players: int
    version: str
    official: bool
    pve: bool | None
    password: bool | None
    battleye: bool | None
    platforms: tuple[str, ...]
    cluster: str
    day: str
    mods: list[str]

    def settings(self) -> dict[str, str]:
        out = {"official": "1" if self.official else "0", "platforms": "+".join(self.platforms),
               "cluster": self.cluster, "day": self.day, "mod_count": str(len(self.mods)),
               "mod_ids": ",".join(self.mods)}
        for k, v in (("pve", self.pve), ("battleye", self.battleye)):
            if v is not None:
                out[k] = "1" if v else "0"
        return {k: v for k, v in out.items() if v}


def entry_of(d: dict, official_list: bool) -> Entry | None:
    ip = str(d.get("IP") or "").strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None
    port = _int(d.get("Port"))
    if not 0 < port < 65536:
        return None
    return Entry(
        ip=ip, port=port,
        name=str(d.get("Name") or d.get("SessionName") or "").strip(),
        map=str(d.get("MapName") or ""),
        players=max(0, _int(d.get("NumPlayers"))), max_players=max(0, _int(d.get("MaxPlayers"))),
        version=f"{_int(d.get('BuildId'))}.{_int(d.get('MinorBuildId'))}",
        official=official_list or _flag(d.get("IsOfficial")) is True,
        pve=_flag(d.get("SessionIsPve")), password=_flag(d.get("HasPassword")),
        battleye=_flag(d.get("Battleye")), platforms=platforms(d.get("PlatformType")),
        cluster=str(d.get("ClusterId") or "").strip(), day=str(d.get("DayTime") or "").strip(),
        mods=mod_ids(d.get("ModIDs")),
    )


def keep(e: Entry) -> bool:
    """Every official server; unofficial ones that are public or have players."""
    return e.official or not e.password or e.players > 0


_last: dict[tuple[str, int], Entry] = {}


async def fetch(client: httpx.AsyncClient | None = None) -> list[Entry]:
    own = client is None
    client = client or httpx.AsyncClient(follow_redirects=True)
    out: list[Entry] = []
    try:
        for which, url in LISTS.items():
            r = await client.get(url, timeout=120, headers={"User-Agent": "LauncherDB scanner"})
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict):
                data = next((v for v in data.values() if isinstance(v, list)), [])
            entries = [e for e in (entry_of(d, which == "official") for d in data if isinstance(d, dict)) if e]
            kept = [e for e in entries if keep(e)]
            log.info("ARK %s list: %d servers (%d MB), %d kept, %d empty password-protected left out",
                     which, len(entries), len(r.content) // 1_000_000, len(kept), len(entries) - len(kept))
            out += kept
    finally:
        if own:
            await client.aclose()
    if not out:
        raise RuntimeError("both ARK server lists came back empty")
    return out


async def listed(client: httpx.AsyncClient | None = None) -> list[steam.ListedServer]:
    """The lists as ListedServer entries (what the rest of the scanner works with)."""
    entries = await fetch(client)
    log_overview(entries)
    _last.clear()
    out = []
    for e in entries:
        if (e.ip, e.port) in _last:   # an official entry wins over a duplicate unofficial one
            continue
        _last[(e.ip, e.port)] = e
        out.append(steam.ListedServer(e.ip, e.port, e.port, None, e.name, e.map, e.version,
                                      e.players, e.max_players, "", password=e.password))
    return out


def entry_for(s: steam.ListedServer) -> Entry | None:
    return _last.get((s.ip, s.query_port))


def info_for(s: steam.ListedServer) -> a2s.ServerInfo | None:
    """What an A2S reply would have said, from the list entry: being on the list means the
    server reported in to Wildcard / Nitrado in the last few minutes."""
    e = entry_for(s)
    if e is None:
        return None
    return a2s.ServerInfo(e.name, e.map, "ark", "ARK: Survival Ascended", config.APP_ID, e.players,
                          e.max_players, 0, "d", "w", bool(e.password), False, e.version, game_port=e.port)


@dataclass
class AsaTags:
    settings: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    discord: str | None = None
    pve: bool | None = None
    modded: bool | None = None
    # core fields every game's tags have
    official: bool | None = False
    queue: int | None = None
    perspective: str | None = None
    battleye: bool | None = None
    private_hive: bool | None = None
    shard: str | None = None
    time_accel: float | None = None
    night_accel: float | None = None
    game_time: str | None = None
    born = None


def parse(settings: dict[str, str] | None, name: str | None) -> AsaTags:
    """Tags from the stored settings (the list entry, Entry.settings): official or community,
    pve or pvp, crossplay / pc-only / console-only, modded or vanilla, battleye, cluster."""
    st = dict(settings or {})
    official = st.get("official") == "1"
    battleye = {"1": True, "0": False}.get(st.get("battleye", ""))
    t = AsaTags(settings=st, official=official, battleye=battleye)
    tags = ["official" if official else "community"]
    if st.get("pve") in ("0", "1"):
        t.pve = st["pve"] == "1"
        tags.append("pve" if t.pve else "pvp")
    pt = platform_tag(tuple(p for p in st.get("platforms", "").split("+") if p))
    if pt:
        tags.append(pt)
    mc = _int(st.get("mod_count"))
    if "mod_count" in st or official:
        t.modded = mc > 0
        tags.append("modded" if t.modded else "vanilla")
    if battleye:
        tags.append("battleye")
    if st.get("cluster"):
        tags.append("cluster")
    if st.get("day"):
        t.game_time = f"day {st['day']}"
    t.tags = tags
    t.discord = names.discord(name or "")
    return t


def mod_list(settings: dict | None) -> list[tuple[int, str]] | None:
    """A server's mods for the mod history (server_mods): CurseForge project IDs in the order
    the list gives them. None when there's no list entry to read."""
    if settings is None:
        return None
    return [(int(m), "") for m in (settings.get("mod_ids") or "").split(",") if m.strip().isdigit()]


def log_overview(entries: list[Entry]) -> None:
    """One line per check: what the kept lists look like."""
    by_map: Counter = Counter()
    for e in entries:
        by_map[map_display(e.map)] += e.players
    log.info("ARK kept: %d servers (%d official), %d players; platforms %s; busiest maps %s",
             len(entries), sum(1 for e in entries if e.official), sum(e.players for e in entries),
             dict(Counter(platform_tag(e.platforms) for e in entries)), by_map.most_common(6))
