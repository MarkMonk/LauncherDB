import struct

from launcherdb import a2s, playerlist
from launcherdb.a2s import Player
from launcherdb.playerlist import ListSummary


def _packet(players):
    out = bytes([0x44, len(players)])
    for name, score, dur in players:
        out += b"\x00" + name.encode() + b"\x00" + struct.pack("<lf", score, dur)
    return out


def test_parse_players_and_short_packets():
    ps = a2s.parse_players(_packet([("Alice", 3, 120.5), ("", 0, 0.0)]))
    assert ps == [Player("Alice", 3, 120.5), Player("", 0, 0.0)]
    # count says 5, only 1 sent
    short = bytes([0x44, 5]) + b"\x00Bob\x00" + struct.pack("<lf", 0, 10.0)
    assert len(a2s.parse_players(short)) == 1


def real_list(n):
    return [Player(f"player{i}", 0, 60.0 * (i + 1) + 7) for i in range(n)]


def test_summary_counts_only():
    s = ListSummary.of(real_list(40) + [Player(" ", 0, 0.2), Player("player1", 0, 30)])
    assert s.count == 42 and s.named == 40 and s.zero_time == 1 and s.same_time <= 2


def test_verdicts():
    real = ListSummary.of(real_list(55))
    assert playerlist.verdict(60, 0, real) == "confirmed"            # 55 named >= 70% of 60
    assert playerlist.verdict(127, 0, ListSummary.of(real_list(12))) == "fake"    # far too short
    assert playerlist.verdict(127, 0, ListSummary.of([])) == "fake"
    # DayZ sends blank names: a full list of unnamed entries still confirms the count
    blank = ListSummary.of([Player("", 0, 60.0 * (i + 1) + 7) for i in range(120)])
    assert playerlist.verdict(127, 0, blank) == "confirmed"
    all_new = ListSummary.of([Player(f"p{i}", 0, 0.0) for i in range(100)])
    assert playerlist.verdict(100, 0, all_new) == "fake"
    same_minute = ListSummary.of([Player(f"p{i}", 0, 3600 + i * 0.5) for i in range(100)])
    assert playerlist.verdict(100, 0, same_minute) == "fake"
    assert playerlist.verdict(20, 18, ListSummary.of([])) is None   # not claiming more than Steam
    assert playerlist.verdict(60, 0, None) is None                  # no list to judge


def test_honest_count():
    assert playerlist.honest_count(60, 0, "confirmed") == 60
    assert playerlist.honest_count(127, 0, "fake") == 0
    assert playerlist.honest_count(127, 0, None) == 0
    assert playerlist.honest_count(None, 7, None) == 7
