"""SCUM servers: official detection and tags from the name and the master record.

SCUM servers aren't on Steam's server list and answer no A2S queries; the scanner reads
SCUM's own master list instead (scum_master.py), which gives name, players, slots, version,
in-game time, ticks per second, a server class, flags and a play style for every server.
What's different from the other games:

- No Steam Workshop (mods are copied onto servers by hand), so there are no mod lists.
- No player lists, so no fake-list check and no restart detection.
- Gamepires' own servers are named "SCUM Server Official ..." (Beginner, Hardcore, ...);
  everything else is community-run (mostly G-Portal, the official host, and Nitrado etc.).
- The master record's extra fields are kept in servers.settings (server_class, playstyle,
  flags, tps, time); apart from the password lock (flag 0x02, scum_master.py) their meanings
  aren't documented, so the full scan logs how they're
  spread (and against official names) to work them out.
- Tags come from the name, where SCUM admins advertise their rules: pvp, pve, pvp-pve,
  vanilla, hardcore, roleplay, beginner, modded, loot:x<n>, plus playstyle:<n>.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from collections import Counter

from . import names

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


def log_fields(results, log=None) -> None:
    """Log how the master record's undocumented fields are spread, split by official name,
    plus a few example servers, so their meanings can be worked out from real data."""
    import logging
    log = log or logging.getLogger(__name__)
    rows = [(r.info.name, r.info.players, r.info.max_players, r.settings or {}) for r in results if r.info]
    for key in ("server_class", "playstyle", "flags", "record"):
        for official in (True, False):
            c = Counter(st.get(key) for n, p, m, st in rows if is_official(n) == official)
            if c:
                log.info("SCUM %s (%s): %s", key, "official" if official else "community",
                         dict(c.most_common(8)))
    busiest = sorted(rows, key=lambda x: -x[1])
    for n, p, m, st in busiest[:5] + busiest[len(busiest) // 2:len(busiest) // 2 + 3]:
        log.info("SCUM sample: %r %d/%d %s", n[:70], p, m, st)
