"""Database round trip. Runs only when TEST_DATABASE_URL points at an empty test database."""
import datetime as dt
import os

import pytest

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def conn(monkeypatch):
    from launcherdb import config, db
    monkeypatch.setattr(config, "DATABASE_URL", URL)
    c = db.connect()
    with c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    c.commit()
    db.init_schema(c)
    db.init_schema(c)  # must be safe to run twice
    yield c
    c.close()


def test_scan_results_round_trip(conn):
    from launcherdb import a2s, db, steam
    from launcherdb.scan import Result, _write_results

    listed = steam.ListedServer("1.2.3.4", 27016, 2302, "9028", "Old name", "chernarusplus",
                                "1.29", 10, 60, "battleye,no3rd")
    info = a2s.ServerInfo("New name", "chernarusplus", "dayz", "DayZ", 0, 12, 60, 0, "d", "l",
                          False, True, "1.29", game_port=2302,
                          keywords="battleye,no3rd,privHive,mod,lqs3,etm6.000000")
    offline = steam.ListedServer("5.6.7.8", 27016, 2302, None, "Ghost", "enoch", "1.29", 60, 60, "")

    t1 = dt.datetime(2026, 12, 8, 4, 0, tzinfo=dt.timezone.utc)
    t2 = t1 + dt.timedelta(hours=2)
    _write_results(conn, [Result(listed, info, [(1559212036, "CF"), (2116151222, "Expansion")], "a2s"),
                          Result(offline)], t1, with_mods=True)
    info.players = 30
    info.keywords = "battleye,no3rd,privHive,mod,lqs7,etm6.000000,12:30"
    _write_results(conn, [Result(listed, info), Result(offline)], t2, with_mods=False)

    db.save_workshop_items(conn, [steam.WorkshopItem(1559212036, "public", title="CF", requires=[1]),
                                  steam.WorkshopItem(2116151222, "removed")])
    db.save_daily_stats(conn, t1.date(), servers_listed=2, servers_answered=1, steam_total_players=None)
    db.save_daily_stats(conn, t1.date(), steam_total_players=40000)

    with conn.cursor() as cur:
        cur.execute("SELECT count(*), count(last_answered) FROM servers")
        assert cur.fetchone() == (2, 1)
        cur.execute("SELECT current_name FROM servers WHERE ip = '1.2.3.4'")
        assert cur.fetchone()[0] == "New name"
        cur.execute("SELECT count(*) FROM server_names")
        assert cur.fetchone()[0] == 2  # New name + Ghost
        cur.execute("""SELECT players_peak, players_sum, checks, answered_checks, perspective
                       FROM server_snapshots s JOIN servers v ON v.id = s.server_id
                       WHERE v.ip = '1.2.3.4'""")
        assert cur.fetchone() == (30, 42, 2, 2, "1PP")
        cur.execute("""SELECT checks, answered_checks FROM server_snapshots s
                       JOIN servers v ON v.id = s.server_id WHERE v.ip = '5.6.7.8'""")
        assert cur.fetchone() == (2, 0)
        cur.execute("SELECT mod_id, load_order FROM server_mods ORDER BY load_order")
        assert cur.fetchall() == [(1559212036, 0), (2116151222, 1)]
        cur.execute("SELECT title, status FROM mods ORDER BY workshop_id")
        assert cur.fetchall() == [("CF", "public"), (None, "removed")]
        cur.execute("SELECT requires_mod_id FROM mod_dependencies")
        assert cur.fetchall() == [(1,)]
        cur.execute("SELECT servers_listed, steam_total_players FROM daily_stats")
        assert cur.fetchone() == (2, 40000)
        cur.execute("""SELECT s.map_name, official, battleye, modded, time_accel, queue_peak
                       FROM server_snapshots s JOIN servers v ON v.id = s.server_id
                       WHERE v.ip = '1.2.3.4'""")
        assert cur.fetchone() == ("Chernarus", False, True, True, 6.0, 7)
        cur.execute("SELECT map_name, is_official, tags FROM servers WHERE ip = '1.2.3.4'")
        assert cur.fetchone() == ("Chernarus", False, ["battleye", "mod", "no3rd", "privhive"])
        cur.execute("SELECT map_name, is_official FROM servers WHERE ip = '5.6.7.8'")
        assert cur.fetchone() == ("Livonia", None)   # no tags published: unknown, not official
        cur.execute("""SELECT queue, game_time FROM player_checks c JOIN servers v ON v.id = c.server_id
                       WHERE v.ip = '1.2.3.4' ORDER BY checked_at""")
        assert cur.fetchall() == [(3, None), (7, "12:30")]
    assert db.mods_needing_details(conn) == []
