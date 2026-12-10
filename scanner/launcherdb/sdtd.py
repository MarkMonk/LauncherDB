"""7 Days to Die server settings, from A2S_RULES.

A 7 Days to Die server answers A2S_RULES with its settings as plain key/value pairs:
the description and website shown in the in-game browser, region, language, game
difficulty, world, version, PvP mode, Easy Anti-Cheat, crossplay and more (names vary a
little between versions, so every key is kept as sent in servers.settings and the useful
ones are read case-insensitively from several possible names). They are fetched in the
daily full scan.

servers.tags gets the ones worth filtering on: language:<x>, region:<x>, difficulty:<n>,
pvp:<mode>, eac, crossplay, password, modded. The object also carries the core fields
the scanner expects of every game's tags (official, queue, perspective, ...), all empty.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import names

# setting -> keys it may be sent under (compared lower-case)
KEYS = {
    "description": ("serverdescription", "description"),
    "website": ("serverwebsiteurl", "websiteurl", "website"),
    "region": ("region",),
    "language": ("language",),
    "difficulty": ("gamedifficulty", "difficulty"),
    "world": ("levelname", "gameworld", "worldname"),
    "game_name": ("gamename",),
    "game_mode": ("gamemode",),
    "version": ("version", "serverversion"),
    "pvp": ("playerkillingmode", "pvpmode"),
    "eac": ("eacenabled", "eac"),
    "crossplay": ("allowcrossplay", "crossplay", "crossplayenabled"),
    "password": ("ispasswordprotected", "password"),
    "modded": ("moddedconfig", "modded", "requiresmod"),
    "server_time": ("currentservertime",),
    "day_length": ("daynightlength",),
    "blood_moon_every": ("bloodmoonfrequency",),
    "max_players": ("maxplayers", "serverMaxPlayerCount".lower()),
    "platform": ("platform", "serverplatform"),
}
PVP_MODES = {"0": "no_killing", "1": "allies_only", "2": "strangers_only", "3": "everyone"}
TICKS_PER_DAY = 24000


def _truthy(v: str | None) -> bool | None:
    if v is None or v == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class SdtdTags:
    settings: dict[str, str] = field(default_factory=dict)   # every rule, as sent
    tags: list[str] = field(default_factory=list)
    description: str | None = None
    website: str | None = None
    discord: str | None = None
    region: str | None = None
    language: str | None = None
    difficulty: int | None = None
    world: str | None = None
    version: str | None = None
    pvp: str | None = None
    eac: bool | None = None
    crossplay: bool | None = None
    password: bool | None = None
    modded: bool | None = None
    day: int | None = None                 # in-game day, from the server's clock
    # core fields every game's tags have; 7 Days to Die has no official servers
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


def decode(raw: list[tuple[bytes, bytes]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in raw:
        key = k.decode("utf-8", "replace").strip()
        if key:
            out[key] = v.decode("utf-8", "replace").strip()
    return out


def parse(settings: dict[str, str]) -> SdtdTags:
    low = {k.lower(): v for k, v in settings.items()}

    def get(name: str) -> str | None:
        for k in KEYS[name]:
            if k in low and low[k] != "":
                return low[k]
        return None

    t = SdtdTags(settings=dict(settings))
    t.description = get("description")
    t.website = get("website")
    t.discord = names.discord(t.website or "") or names.discord(t.description or "")
    t.region = get("region")
    t.language = get("language")
    d = get("difficulty")
    t.difficulty = int(d) if d and d.lstrip("-").isdigit() else None
    t.world = get("world")
    t.version = get("version")
    p = get("pvp")
    t.pvp = PVP_MODES.get(p, p) if p is not None else None
    t.eac = _truthy(get("eac"))
    t.crossplay = _truthy(get("crossplay"))
    t.password = _truthy(get("password"))
    t.modded = _truthy(get("modded"))
    st = get("server_time")
    if st and st.isdigit():
        t.day = int(st) // TICKS_PER_DAY + 1
    tags = []
    if t.language:
        tags.append(f"language:{t.language.lower()}")
    if t.region:
        tags.append(f"region:{t.region.lower()}")
    if t.difficulty is not None:
        tags.append(f"difficulty:{t.difficulty}")
    if t.pvp:
        tags.append(f"pvp:{t.pvp}")
    for flag in ("eac", "crossplay", "password", "modded"):
        if getattr(t, flag):
            tags.append(flag)
    t.tags = tags
    return t
