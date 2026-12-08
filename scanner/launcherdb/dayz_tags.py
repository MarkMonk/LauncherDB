"""Parse the tag string DayZ servers publish (A2S_INFO keywords / Steam list gametype).

Typical value:
    battleye,no3rd,external,privHive,shard,lqs12,etm6.000000,entm8.000000,mod,1.28.159135,18:42

    battleye      BattlEye anti-cheat on
    no3rd         first person only (1PP); absent = third person allowed (3PP)
    privHive      private (community) hive; absent = Bohemia's public hive (official servers)
    shard         official shard server
    external      external database
    lqs<N>        login queue size (players waiting)
    etm<x>        day time acceleration
    entm<x>       night time acceleration
    mod           server runs mods
    HH:MM         current in-game time
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_TIME = re.compile(r"^\d{1,2}:\d{2}$")
_VERSION = re.compile(r"^\d+\.\d+(\.\d+)*$")


@dataclass
class DayZTags:
    tags: list[str] = field(default_factory=list)   # flag tags, lower-case, without values
    perspective: str | None = None                  # '1PP' / '3PP'
    battleye: bool | None = None
    private_hive: bool | None = None
    official: bool | None = None
    shard: bool | None = None
    modded: bool | None = None
    queue: int | None = None
    time_accel: float | None = None
    night_accel: float | None = None
    game_time: str | None = None


def _num(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def parse(raw: str | None) -> DayZTags:
    out = DayZTags()
    if not raw or not raw.strip():
        return out
    flags: set[str] = set()
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        low = part.lower()
        if _TIME.match(part):
            out.game_time = part.zfill(5)
        elif _VERSION.match(part):
            continue  # game version, stored separately
        elif low.startswith("entm") and _num(low[4:]) is not None:
            out.night_accel = _num(low[4:])
        elif low.startswith("etm") and _num(low[3:]) is not None:
            out.time_accel = _num(low[3:])
        elif low.startswith("lqs") and low[3:].isdigit():
            out.queue = int(low[3:])
        else:
            flags.add(low)
    out.tags = sorted(flags)
    out.perspective = "1PP" if "no3rd" in flags else "3PP"
    out.battleye = "battleye" in flags
    out.private_hive = "privhive" in flags
    out.official = not out.private_hive
    out.shard = "shard" in flags
    out.modded = "mod" in flags
    return out
