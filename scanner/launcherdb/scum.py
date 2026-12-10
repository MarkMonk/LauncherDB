"""SCUM servers: official detection, tags from the name, settings from A2S_RULES.

SCUM servers are on Steam's server list through their query port (game port + 2), so the
scanner works as for the other games. What's different:

- No Steam Workshop (mods are copied onto servers by hand), so there are no mod lists.
- Gamepires' own servers are named "SCUM Server Official ..." (Beginner, Hardcore, ...);
  everything else is community-run (mostly G-Portal, the official host, and Nitrado etc.).
- Whatever a server sends in A2S_RULES is kept as sent in servers.settings (SCUM's keys
  aren't documented; the first full scan logs a few examples so the useful ones can be
  turned into tags later).
- Tags come from the server name, where SCUM admins advertise their rules: pvp, pve,
  pvp-pve, vanilla, hardcore, roleplay, beginner, loot:x<n>, plus anything found in the
  keywords that looks like name:value.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import names, sdtd

_OFFICIAL = re.compile(r"^\W*SCUM\s+(?:Server\s+)?Official\b", re.I)
_WORDS = {
    "pvp-pve": re.compile(r"\bPV[PE]\s*[/&+\-|]\s*PV[PE]\b", re.I),
    "pvp": re.compile(r"\bPVP\b", re.I),
    "pve": re.compile(r"\bPVE\b", re.I),
    "vanilla": re.compile(r"\bvanilla\b", re.I),
    "hardcore": re.compile(r"\bhard\s?core\b", re.I),
    "roleplay": re.compile(r"\b(?:role\s?play|RP)\b", re.I),
    "beginner": re.compile(r"\b(?:beginners?|newbies?|noobs?)\b", re.I),
    "modded": re.compile(r"\bmodded\b", re.I),
}
_LOOT = re.compile(r"(?<![\w.])(?:x\s?(\d{1,2}(?:\.\d)?)|(\d{1,2}(?:\.\d)?)\s?x)(?![\w.])", re.I)
_KV = re.compile(r"^([a-z][a-z0-9_]{0,24}):([\w.\-]{1,32})$", re.I)

decode = sdtd.decode   # A2S_RULES as plain key/value text, same as 7 Days to Die


@dataclass
class ScumTags:
    settings: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    discord: str | None = None
    loot: float | None = None   # loot/XP multiplier advertised in the name ("x3", "5x")
    modded: bool | None = None  # says "modded" in the name (no Workshop, so nothing more certain)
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


def is_official(name: str | None) -> bool:
    return bool(_OFFICIAL.search(name or ""))


def parse(settings: dict[str, str] | None, keywords: str | None, name: str | None) -> ScumTags:
    settings = dict(settings or {})
    t = ScumTags(settings=settings, official=is_official(name))
    text = name or ""
    tags: list[str] = []
    if _WORDS["pvp-pve"].search(text):
        tags.append("pvp-pve")
    else:
        tags += [w for w in ("pvp", "pve") if _WORDS[w].search(text)]
    tags += [w for w in ("vanilla", "hardcore", "roleplay", "beginner", "modded") if _WORDS[w].search(text)]
    m = _LOOT.search(text)
    if m:
        v = float(m.group(1) or m.group(2))
        if 1 < v <= 50:
            t.loot = v
            tags.append(f"loot:x{v:g}")
    for tok in re.split(r"[,;\s]+", keywords or ""):
        kv = _KV.match(tok)
        if kv:
            tag = f"{kv.group(1).lower()}:{kv.group(2).lower()}"
            if tag not in tags:
                tags.append(tag)
    t.tags = tags
    t.modded = "modded" in tags or None
    t.discord = names.discord(text) or next(
        (d for d in (names.discord(v) for v in settings.values()) if d), None)
    return t


def sample(name: str, keywords: str, settings: dict[str, str] | None, width: int = 60) -> str:
    """One log line showing what a server sends, to learn SCUM's keys from real servers."""
    rules = ", ".join(f"{k}={v[:width]!r}" for k, v in list((settings or {}).items())[:25])
    return f"{name[:60]!r} keywords={keywords[:200]!r} rules=[{rules}]"
