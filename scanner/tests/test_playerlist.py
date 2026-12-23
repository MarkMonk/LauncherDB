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
    assert playerlist.verdict(60, 20, real) == "confirmed"           # 55 named >= 70% of 60, Steam backs a third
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


def test_full_list_cannot_settle_a_bigger_claim():
    from launcherdb import playerlist
    full = playerlist.ListSummary(251, 245, 0, 0)
    assert playerlist.verdict(1000, 900, full) is None              # Rust: 1,000 claimed, list tops out
    assert playerlist.verdict(120, 0, playerlist.ListSummary(0, 0, 0, 0)) == "fake"   # empty list still fake


def test_timing_checks_can_be_off(monkeypatch):
    from launcherdb import config, playerlist
    same_minute = playerlist.ListSummary(80, 80, 0, 70)
    assert playerlist.verdict(80, 40, same_minute) == "fake"
    monkeypatch.setattr(config, "LIST_TIMING_CHECKS", False)       # Rust
    assert playerlist.verdict(80, 40, same_minute) == "confirmed"


def test_rust_counts_come_from_keywords_when_higher():
    from launcherdb import a2s, scan
    info = a2s.ServerInfo("Big", "Procedural Map", "rust", "Rust", 0, 253, 255, 0, "d", "l", False, True,
                          "2581", keywords="mp1000,cp812,qp40,v2581,EU")
    scan.uncap_rust_counts(info)
    assert (info.players, info.max_players) == (812, 1000)
    small = a2s.ServerInfo("Small", "m", "rust", "Rust", 0, 12, 100, 0, "d", "l", False, True, "2581",
                           keywords="mp100,cp11")
    scan.uncap_rust_counts(small)                                   # a lower tag never lowers the reply
    assert (small.players, small.max_players) == (12, 100)


def test_named_list_steam_does_not_back_is_fake_on_dayz(monkeypatch):
    """21 Dec 2026: 127-player lists, every name with digits, Steam at 0 (probe_lists.py)."""
    from launcherdb import config
    made_up = ListSummary.of([Player(f"Ivan{i}", 0, 7200 - i * 30) for i in range(127)])
    assert playerlist.verdict(127, 0, made_up) == "fake"
    assert playerlist.verdict(127, 30, made_up) == "fake"           # Steam under 30% of the claim
    assert playerlist.verdict(127, 60, made_up) == "confirmed"      # Steam backs it: named lists are fine
    blank = ListSummary.of([Player("", 0, 7200 - i * 30) for i in range(127)])
    assert playerlist.verdict(127, 0, blank) == "confirmed"         # real DayZ lists are blank
    monkeypatch.setattr(config, "IS_DAYZ", False)                   # other games do send names
    assert playerlist.verdict(127, 0, made_up) == "confirmed"


def test_list_cannot_disprove_a_claim_it_cannot_carry():
    """Rusty Moose, Atlas and WARBANDITS (Rust, 23 Dec 2026): 400+ players, cut-off lists."""
    part = ListSummary.of([Player(f"p{i}", 0, 60.0 * i + 5) for i in range(144)])
    assert playerlist.verdict(400, 300, part) is None
    assert playerlist.verdict(400, 0, ListSummary.of([])) == "fake"       # an empty list still does
    assert playerlist.verdict(220, 10, part) == "fake"                    # 144 of 220 is under 70%
