"""Check a server's claimed player count against the player list it returns (A2S_PLAYER).

Many DayZ servers inflate the player count in their A2S_INFO reply to rank higher in
launchers, while telling Steam's list they have 0. The player list settles which figure is
true: a real busy server lists that many distinct, named players who have been connected
for a while. A faked count usually comes with an empty or short list, blank names, every
player at 0 seconds, or everyone connected for the same time.

Only counts are kept. Player names are never stored.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from . import config


@dataclass
class ListSummary:
    count: int          # entries returned
    named: int          # distinct non-blank names
    zero_time: int      # connected for under a second
    same_time: int      # largest group connected for the same whole minute

    @classmethod
    def of(cls, players) -> "ListSummary":
        names = {p.name.strip() for p in players if p.name and p.name.strip()}
        minutes = Counter(int(p.duration // 60) for p in players if p.duration >= 1)
        return cls(
            count=len(players),
            named=len(names),
            zero_time=sum(1 for p in players if p.duration < 1),
            same_time=max(minutes.values()) if minutes else 0,
        )


def verdict(claimed: int | None, steam: int | None, s: ListSummary | None) -> str | None:
    """'confirmed' when the list backs the claimed count, 'fake' when it clearly doesn't,
    None when there is nothing to judge (no claim above Steam's count, or no list)."""
    if s is None or claimed is None:
        return None
    if claimed <= (steam or 0) + config.INFLATION_MARGIN:
        return None  # not claiming more than Steam lists: nothing to settle
    need = claimed * config.PLAYER_LIST_MATCH
    if s.named < need:
        return "fake"
    if s.count >= 10 and (s.zero_time > 0.5 * s.count or s.same_time > 0.6 * s.count):
        return "fake"  # names present, but nobody has been connected, or all joined at once
    return "confirmed"


def honest_count(a2s: int | None, steam: int | None, v: str | None) -> int:
    """Players to count in stats: the server's own figure when its list confirms it,
    otherwise the lower of its own figure and Steam's."""
    if v == "confirmed" and a2s is not None:
        return a2s
    known = [p for p in (a2s, steam) if p is not None]
    return min(known) if known else 0
