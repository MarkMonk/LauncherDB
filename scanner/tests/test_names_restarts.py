import datetime as dt

from launcherdb import names, playerlist, restarts
from launcherdb.a2s import Player

TODAY = dt.date(2026, 12, 9)


def test_discord_invites():
    assert names.discord("DeerIsle | discord.gg/AbC12 | PVE") == "discord.gg/AbC12"
    assert names.discord("join Discord.com/invite/Q9z") == "discord.gg/Q9z"
    assert names.discord("dsc.gg/myserver") == "dsc.gg/myserver"
    assert names.discord("Discord gg/xyz") == "discord.gg/xyz"
    assert names.discord("No discord here") is None


def test_wipe_dates():
    p = lambda n: names.parse(n, TODAY)  # noqa: E731
    assert p("FRESH WIPE 05.12").wipe_date == dt.date(2026, 12, 5)
    assert p("Wiped 12/05 | 1PP").wipe_date == dt.date(2026, 12, 5)       # US order, only sensible reading
    assert p("ВАЙП 01.12 | PVE").wipe_date == dt.date(2026, 12, 1)
    assert p("wipe 2026-11-30").wipe_date == dt.date(2026, 11, 30)
    assert p("Fresh wipe 5th Dec").wipe_date == dt.date(2026, 12, 5)
    assert p("Next wipe: Dec 20").wipe_date == dt.date(2026, 12, 20)
    assert p("Wiped 28.12.25").wipe_date is None                          # a year ago: outside the window
    assert p("DayZ v1.29 | wiped").wipe_date is None                      # a version, not a date
    assert p("KOTH 12:00 wipe").wipe_date is None
    assert p("Server 05.12 | PVP").wipe_date is None                      # date without a wipe word
    assert p("Fresh Wipe! | Trader").fresh_claim
    assert not p("FRESH WIPE 05.12").fresh_claim                         # dated beats the claim


def test_new_year_rollover():
    assert names.parse("WIPE 30.12", dt.date(2027, 1, 3)).wipe_date == dt.date(2026, 12, 30)


def test_list_summary_longest_and_first_group():
    s = playerlist.ListSummary.of([Player("", 0, 3000.0), Player("", 0, 2900.0), Player("", 0, 2500.0),
                                   Player("", 0, 100.0)])
    assert (s.longest, s.first_group) == (3000, 3)
    assert playerlist.ListSummary.of([]).longest == 0


def _times(hours, start, n, jitter=0):
    base = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=start)
    return [base + dt.timedelta(hours=hours * i, minutes=(jitter if i % 2 else -jitter)) for i in range(n)]


def test_schedule_finds_interval_and_time():
    assert restarts.schedule(_times(3, 60, 12, jitter=6))[:2] == (180, 60)
    assert restarts.schedule(_times(4, 125, 10))[:2] == (240, 125)        # 02:05, 06:05 ... 22:05
    assert restarts.schedule(_times(6, 0, 8))[:2] == (360, 0)
    assert restarts.schedule(_times(24, 300, 4))[:2] == (1440, 300)
    # every 3h but only every other restart seen still reads 6h (documented limit)
    assert restarts.schedule(_times(6, 30, 6))[0] == 360


def test_schedule_needs_enough_consistent_data():
    assert restarts.schedule(_times(3, 0, 3)) is None                    # too few
    assert restarts.schedule(_times(1, 0, 6)) is None                    # spans under 20 hours
    rnd = [dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=m)
           for m in (0, 517, 1290, 1801, 2410, 3333, 4100, 5222)]
    assert restarts.schedule(rnd) is None


def test_next_restart():
    at = dt.datetime(2026, 12, 9, 23, 50, tzinfo=dt.timezone.utc)
    assert restarts.next_restart(180, 60, at) == dt.datetime(2026, 12, 10, 1, 0, tzinfo=dt.timezone.utc)
    at = dt.datetime(2026, 12, 9, 1, 0, tzinfo=dt.timezone.utc)
    assert restarts.next_restart(180, 60, at) == dt.datetime(2026, 12, 9, 4, 0, tzinfo=dt.timezone.utc)
