"""Check a server's claimed player count against the player list it returns (A2S_PLAYER).

Many DayZ servers inflate the player count in their A2S_INFO reply to rank higher in
launchers, while telling Steam's list they have 0. The player list settles which figure is
true: a real busy server returns about that many entries, connected for varied lengths of
time. A faked count usually comes with an empty or short list, every entry at 0 seconds, or
everyone connected for the same time.

DayZ sends blank player names (checked 9 Dec 2026: 416 honest servers, all lists non-empty,
none with names), so the verdict counts entries, not names.

Only counts are kept. Player names are never stored.
"""
from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass

from . import config


@dataclass
class ListSummary:
    count: int          # entries returned
    named: int          # distinct non-blank names
    zero_time: int      # connected for under a second
    same_time: int      # largest group connected for the same whole minute
    longest: int = 0     # longest connection in seconds: the server restarted at least this long ago
    first_group: int = 0  # players who joined within 10 minutes of the longest-connected one
    median: int | None = None  # typical (median) connected time in seconds; stored for Rust only
    times: tuple[float, ...] = ()   # Rust: every connected time, for the uptime comparison; never stored

    @classmethod
    def of(cls, players) -> "ListSummary":
        names = {p.name.strip() for p in players if p.name and p.name.strip()}
        minutes = Counter(int(p.duration // 60) for p in players if p.duration >= 1)
        longest = max((p.duration for p in players if p.duration < 30 * 86400), default=0)
        return cls(
            count=len(players),
            named=len(names),
            zero_time=sum(1 for p in players if p.duration < 1),
            same_time=max(minutes.values()) if minutes else 0,
            longest=int(longest),
            median=int(statistics.median(sane)) if (sane := [p.duration for p in players
                                                             if 0 <= p.duration < 30 * 86400]) else None,
            times=tuple(p.duration for p in players if 0 <= p.duration < 30 * 86400) if config.IS_RUST else (),
            first_group=sum(1 for p in players if longest >= 1 and longest - 600 <= p.duration <= longest),
        )


def verdict(claimed: int | None, steam: int | None, s: ListSummary | None) -> str | None:
    """'confirmed' when the list backs the claimed count, 'fake' when it clearly doesn't,
    None when there is nothing to judge (no claim above Steam's count, or no list)."""
    if s is None or claimed is None:
        return None
    if claimed <= (steam or 0) + config.INFLATION_MARGIN:
        return None  # not claiming more than Steam lists: nothing to settle
    if s.count >= config.PLAYER_LIST_FULL:
        return None       # a full reply (about 250 entries is all A2S carries) can't settle a bigger claim
    if claimed > config.PLAYER_LIST_FULL and s.count > 0:
        return None       # nor can any list for a claim above that: big Rust servers send a cut-off one
    if s.count < claimed * config.PLAYER_LIST_MATCH:
        return "fake"     # the list is empty or far shorter than the claim
    if (config.IS_DAYZ and s.count >= 20 and s.named >= config.LIST_NAMED_FAKE * s.count
            and (steam or 0) < config.STEAM_SHARE_FAKE * claimed):
        # DayZ servers return blank names; a list full of names that Steam doesn't back is
        # made up. 21 Dec 2026: ~50 servers on 195.208.126.193 / .127.100 claimed 100-127
        # players each, Steam showed 0, every name had digits and nobody's connected time
        # moved in 90 seconds (probe_lists.py).
        return "fake"
    if config.LIST_TIMING_CHECKS and s.count >= 10 and (
            s.zero_time > 0.5 * s.count or s.same_time > 0.6 * s.count):
        return "fake"  # names present, but nobody has been connected, or all joined at once
    return "confirmed"


def rejudge(conn, days: int = 2) -> int:
    """Re-apply verdict() to stored checks (after a rule change). Returns rows changed."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT server_id, checked_at, a2s_players, steam_players, list_count, list_named,
                      list_zero_time, list_same_time, list_verdict
               FROM player_checks
               WHERE list_count IS NOT NULL AND checked_at > now() - %s * interval '1 day'""",
            (days,),
        )
        changes = []
        for sid, at, a2s, steam, cnt, named, zero, same, old in cur.fetchall():
            v = verdict(a2s, steam, ListSummary(cnt, named or 0, zero or 0, same or 0))
            if v != old:
                changes.append((v, sid, at))
        cur.executemany("UPDATE player_checks SET list_verdict = %s WHERE server_id = %s AND checked_at = %s",
                        changes)
    conn.commit()
    return len(changes)


def honest_count(a2s: int | None, steam: int | None, v: str | None) -> int:
    """Players to count in stats: the server's own figure when its list confirms it,
    otherwise the lower of its own figure and Steam's."""
    if v == "confirmed" and a2s is not None:
        return a2s
    known = [p for p in (a2s, steam) if p is not None]
    return min(known) if known else 0
