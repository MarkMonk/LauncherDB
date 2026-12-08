"""Server farms: IPs that list huge numbers of empty DayZ servers.

Steam lists 200,000+ DayZ servers, but most of them sit on a few hundred IPs that each
publish up to 200 empty listings. Querying every one of those would cost hours per scan and
millions of rows a day, and none of them are real places to play.

At list time, an IP counts as a farm when it has at least FARM_MIN_LISTINGS listings and
at least FARM_EMPTY_SHARE of them are empty according to Steam. For a farm:
  - only FARM_SAMPLE listings are queried directly, to record whether it answers at all;
  - the IP is stored once in `farms` (and per day in `farm_daily`), not as hundreds of
    rows in `servers`;
  - listings on that IP that DO have players are kept as normal servers, so a real server
    sharing an IP is not lost (the trust score still notes the farm).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from . import config

# Chinese characters (CJK Unified Ideographs, extension A, compatibility ideographs).
HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
# Japanese kana and Korean hangul, counted separately.
KANA = re.compile(r"[぀-ヿ]")
HANGUL = re.compile(r"[가-힯ᄀ-ᇿ]")


def script_of(name: str | None) -> str | None:
    """'han', 'kana', 'hangul' or None for a server name."""
    if not name:
        return None
    if KANA.search(name):
        return "kana"      # Japanese names usually mix kana with Han characters
    if HANGUL.search(name):
        return "hangul"
    if HAN.search(name):
        return "han"
    return None


@dataclass
class Farm:
    ip: str
    listings: list = field(default_factory=list)   # steam.ListedServer, all on this IP

    @property
    def count(self) -> int:
        return len(self.listings)

    @property
    def empty(self) -> int:
        return sum(1 for s in self.listings if not s.players)

    @property
    def steam_players(self) -> int:
        return sum(s.players for s in self.listings)

    @property
    def maps(self) -> list[str]:
        return [m for m, _ in Counter(s.map for s in self.listings if s.map).most_common(5)]

    @property
    def name_samples(self) -> list[str]:
        seen: list[str] = []
        for s in self.listings:
            if s.name and s.name not in seen:
                seen.append(s.name)
            if len(seen) == 5:
                break
        return seen

    @property
    def scripts(self) -> Counter:
        return Counter(script_of(s.name) for s in self.listings)

    def sample(self, n: int) -> list:
        return sorted(self.listings, key=lambda s: s.query_port)[:n]


def split(listed: list) -> tuple[list, dict[str, Farm]]:
    """Separate real listings from farm listings. Returns (real, farms by IP)."""
    by_ip: dict[str, list] = defaultdict(list)
    for s in listed:
        by_ip[s.ip].append(s)

    real: list = []
    farms: dict[str, Farm] = {}
    for ip, rows in by_ip.items():
        empty = sum(1 for s in rows if not s.players)
        if len(rows) >= config.FARM_MIN_LISTINGS and empty >= config.FARM_EMPTY_SHARE * len(rows):
            farms[ip] = Farm(ip, rows)
            real += [s for s in rows if s.players]   # occupied listings stay real servers
        else:
            real += rows
    return real, farms
