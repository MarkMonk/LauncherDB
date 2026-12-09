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
        assert cur.fetchone() == (10, 20, 2, 2, "1PP")  # lower of own (12, 30) and Steam (10)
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


def test_analysis_round_trip(conn):
    from launcherdb import a2s, analysis, steam
    from launcherdb.scan import Result, _write_results

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def info(name, players):
        return a2s.ServerInfo(name, "enoch", "dayz", "DayZ", 0, players, 60, 0, "d", "l", False, True,
                              "1.28.1", game_port=2302, keywords="battleye,privHive")

    good = steam.ListedServer("1.1.1.1", 27016, 2302, "100", "Good one", "enoch", "1.28.1", 20, 60, "")
    copy = steam.ListedServer("1.1.1.1", 27116, 2402, "100", "Good one", "enoch", "1.28.1", 0, 60, "")
    fake = steam.ListedServer("2.2.2.2", 27016, 2302, "200", "Fake full", "enoch", "1.28.1", 0, 60, "")
    ghost = steam.ListedServer("3.3.3.3", 27016, 2302, None, "Ghost", "enoch", "1.28.1", 0, 60, "")
    _write_results(conn, [Result(good, info("Good one", 20)), Result(copy, info("Good one", 0)),
                          Result(fake, info("Fake full", 60)), Result(ghost)], now, with_mods=False)

    summary = analysis.run(conn, now)
    assert summary["servers"] == 4 and summary["duplicates"] == 1

    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), query_port, trust_score, main_server_id IS NOT NULL FROM servers ORDER BY ip, query_port")
        rows = cur.fetchall()
        assert rows[0] == ("1.1.1.1", 27016, 100, False)
        assert rows[1][3] is True                       # the copy points to the main listing
        assert rows[2][2] == 100 - 35                   # server says 60, Steam lists 0
        cur.execute("SELECT players_peak FROM server_snapshots s JOIN servers v ON v.id = s.server_id "
                    "WHERE v.ip = '2.2.2.2'")
        assert cur.fetchone()[0] == 0                   # stats keep the lower, honest count
        assert rows[3][2] == 100 - 40                   # never answered
        cur.execute("SELECT method, confidence FROM server_links")
        assert cur.fetchall() == [("steam_id", 100)]
        cur.execute("SELECT count(trust_score) FROM server_snapshots")
        assert cur.fetchone()[0] == 4

    assert analysis.set_override(conn, "2.2.2.2:2302", "genuine") == 1   # by game port
    analysis.run(conn, now)
    with conn.cursor() as cur:
        cur.execute("SELECT trust_score, trust_reasons->0->>'code' FROM servers WHERE ip = '2.2.2.2'")
        assert cur.fetchone() == (100, "override")


def test_farms_round_trip_and_trust_reason(conn):
    from launcherdb import a2s, analysis, db, farms, steam
    from launcherdb.scan import Result, _save_farms, _write_results

    now = dt.datetime.now(dt.timezone.utc).replace(hour=1, minute=0, second=0, microsecond=0)
    rows = [steam.ListedServer("6.6.6.6", 27000 + i, 2302, None, "农场 farm", "enoch", "1.28.1", 0, 60, "")
            for i in range(60)]
    rows.append(steam.ListedServer("6.6.6.6", 28000, 2302, "55", "Real on farm IP", "enoch", "1.28.1", 9, 60, ""))
    real, farm_map = farms.split(rows)
    assert len(real) == 1 and farm_map["6.6.6.6"].count == 61

    samples = [Result(s, farm=True) for s in farm_map["6.6.6.6"].sample(3)]
    samples[0].info = a2s.ServerInfo("x", "enoch", "dayz", "DayZ", 0, 0, 60, 0, "d", "l", False, True, "1.28.1")
    _save_farms(conn, farm_map, samples, now)
    _save_farms(conn, farm_map, samples, now + dt.timedelta(hours=2))
    _write_results(conn, [Result(real[0])], now, with_mods=False)
    analysis.run(conn, now + dt.timedelta(hours=2))

    with conn.cursor() as cur:
        cur.execute("SELECT listings, empty_listings, han_names, sample_queried, sample_answered, maps FROM farms")
        assert cur.fetchone() == (61, 60, 60, 3, 1, ["enoch"])
        cur.execute("SELECT checks FROM farm_daily")
        assert cur.fetchone()[0] == 2
        cur.execute("SELECT count(*) FROM servers")
        assert cur.fetchone()[0] == 1            # farm listings are not stored as servers
        cur.execute("SELECT trust_reasons FROM servers")
        assert "on_farm_ip" in {r["code"] for r in cur.fetchone()[0]}

    from launcherdb import config, status
    s = status.collect()
    assert s["farms"]["farm_ips"] == 1 and s["farms"]["han_names"] == 60
    assert s["real_server_name_scripts"]["servers"] == 1


@pytest.mark.asyncio
async def test_light_check_end_to_end_with_farm(conn, monkeypatch):
    from launcherdb import a2s, config, scan, steam
    monkeypatch.setattr(config, "QUERY_RATE", 0)   # no pacing in tests
    listed = [steam.ListedServer("6.6.6.6", 27000 + i, 2302, None, "spam", "enoch", "1.28.1", 0, 60, "")
              for i in range(100)]
    listed += [steam.ListedServer("1.1.1.1", 27016, 2302, "9", "Real", "chernarusplus", "1.28.1", 5, 60,
                                  "battleye,privHive,lqs2")]
    queried = []

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        queried.append((host, port))
        return a2s.ServerInfo("Real", "chernarusplus", "dayz", "DayZ", 0, 5, 60, 0, "d", "l", False, True,
                              "1.28.1", keywords="battleye,privHive,lqs2")

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    await scan.light_check()

    assert len(queried) == 1 + config.FARM_SAMPLE         # the farm is only sampled
    with conn.cursor() as cur:
        cur.execute("SELECT servers_listed, steam_listings, farm_ips, farm_listings, error FROM scan_runs")
        assert cur.fetchone() == (1, 101, 1, 100, None)
        cur.execute("SELECT farm_ips, farm_listings FROM daily_stats")
        assert cur.fetchone() == (1, 100)
        cur.execute("SELECT current_name, map_name, trust_score FROM servers")
        assert cur.fetchone() == ("Real", "Chernarus", 100)


@pytest.mark.asyncio
async def test_chinese_names_left_out_and_counted(conn, monkeypatch):
    from launcherdb import a2s, config, db, scan, steam
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    listed = [steam.ListedServer("1.1.1.1", 27016, 2302, "1", "EU Survival", "enoch", "1.28.1", 5, 60, ""),
              steam.ListedServer("2.2.2.2", 27016, 2302, "2", "中国 生存服务器", "enoch", "1.28.1", 9, 60, ""),
              steam.ListedServer("3.3.3.3", 27016, 2302, "3", "日本サーバー 東京", "enoch", "1.28.1", 3, 60, "")]
    queried = []

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        queried.append(host)
        name = next(s.name for s in listed if s.ip == host)
        return a2s.ServerInfo(name, "enoch", "dayz", "DayZ", 0, 1, 60, 0, "d", "l", False, True, "1.28.1")

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    # a Chinese-named server already stored before the setting existed
    with conn.cursor() as cur:
        db.upsert_server(cur, "dayz", "4.4.4.4", 27016, 2302, None, "老服务器", "enoch", "1.28.1",
                         dt.datetime.now(dt.timezone.utc), True)
        cur.execute("INSERT INTO scan_runs (kind) VALUES ('light')")   # left unfinished by a restart
    conn.commit()
    assert db.close_interrupted_runs(conn) == 1

    await scan.light_check()

    assert sorted(queried) == ["1.1.1.1", "3.3.3.3"]          # Japanese kept, Chinese never queried
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), excluded FROM servers ORDER BY ip")
        assert cur.fetchall() == [("1.1.1.1", None), ("3.3.3.3", None), ("4.4.4.4", "han_name")]
        cur.execute("SELECT excluded_listings, servers_listed FROM scan_runs WHERE error IS NULL")
        assert cur.fetchone() == (1, 2)
        cur.execute("SELECT count(*) FROM servers WHERE trust_score IS NOT NULL")
        assert cur.fetchone()[0] == 2


def test_old_farm_rows_are_excluded_and_status_handles_numbers(conn):
    from launcherdb import analysis, db, farms, scan, status, steam
    from launcherdb.scan import Result, _save_farms, _write_results

    t0 = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=3)
    # before farm handling: farm listings were stored as servers
    old = [steam.ListedServer("6.6.6.6", 27000 + i, 2302, None, "spam spam spam", "enoch", "1.28.1", 0, 60, "")
           for i in range(60)]
    _write_results(conn, [Result(s) for s in old], t0, with_mods=False)
    analysis.run(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM server_links")
        assert cur.fetchone()[0] == 59

    # now the farm is detected; one listing on it has players and is kept
    now = t0 + dt.timedelta(hours=2)
    real_one = steam.ListedServer("6.6.6.6", 27005, 2302, None, "Real now", "enoch", "1.28.1", 8, 60, "")
    real, farm_map = farms.split(old[:5] + [real_one] + old[6:])
    _write_results(conn, [Result(s) for s in real], now, with_mods=False)
    _save_farms(conn, farm_map, [], now)
    scan.analyse(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FILTER (WHERE excluded = 'farm_listing'), count(*) FILTER (WHERE excluded IS NULL) FROM servers")
        assert cur.fetchone() == (59, 1)
        cur.execute("SELECT count(*) FROM server_links")
        assert cur.fetchone()[0] == 0
    s = status.collect()            # must not fail on numeric values
    assert s["farms"]["farm_ips"] == 1


@pytest.mark.asyncio
async def test_light_check_settles_inflated_counts_with_player_lists(conn, monkeypatch):
    from launcherdb import a2s, config, scan, steam
    from launcherdb.a2s import Player
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    listed = [steam.ListedServer("1.1.1.1", 27016, 2302, "1", "Busy real", "enoch", "1.28.1", 0, 60, ""),
              steam.ListedServer("2.2.2.2", 27016, 2302, "2", "Faker", "enoch", "1.28.1", 0, 127, ""),
              steam.ListedServer("3.3.3.3", 27016, 2302, "3", "Honest", "enoch", "1.28.1", 10, 60, "")]
    claims = {"1.1.1.1": 58, "2.2.2.2": 127, "3.3.3.3": 10}
    asked = []

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        return a2s.ServerInfo("x", "enoch", "dayz", "DayZ", 0, claims[host], 127, 0, "d", "l",
                              False, True, "1.28.1")

    async def fake_players(host, port, timeout=2.5):
        asked.append(host)
        if host == "1.1.1.1":
            return [Player(f"p{i}", 0, 300.0 + i * 61) for i in range(56)]
        return []                                       # faked count: empty list

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_players", fake_players)
    await scan.light_check()

    assert sorted(asked) == ["1.1.1.1", "2.2.2.2"]          # only servers claiming more than Steam
    with conn.cursor() as cur:
        cur.execute("""SELECT host(v.ip), c.list_verdict, c.list_named, s.players_peak, v.trust_score
                       FROM player_checks c JOIN servers v ON v.id = c.server_id
                       JOIN server_snapshots s ON s.server_id = v.id ORDER BY v.ip""")
        assert cur.fetchall() == [("1.1.1.1", "confirmed", 56, 58, 100),
                                  ("2.2.2.2", "fake", 0, 0, 100 - 45),
                                  ("3.3.3.3", None, None, 10, 100)]


@pytest.mark.asyncio
async def test_hosting_lookup_caches_and_feeds_status(conn, monkeypatch):
    from launcherdb import config, hosting, status, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "IPINFO_TOKEN", "test-token")
    calls = []

    async def fake_ipinfo(client, ip):
        calls.append(ip)
        return {"1.1.1.1": {"asn": "AS16276", "as_name": "OVH SAS", "as_domain": "ovh.net", "country_code": "FR"},
                "2.2.2.2": {"asn": "AS64500", "as_name": "Tiny Net", "as_domain": "tiny.example", "country_code": "DE"}}[ip]

    async def fake_ptr(ip):
        return "game7.hosthavoc.com" if ip == "2.2.2.2" else None

    monkeypatch.setattr(hosting, "_ipinfo", fake_ipinfo)
    monkeypatch.setattr(hosting, "_ptr", fake_ptr)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    listed = [steam.ListedServer(ip, 27016, 2302, None, f"S {ip}", "enoch", "1.28.1", 3, 60, "")
              for ip in ("1.1.1.1", "2.2.2.2")]
    _write_results(conn, [Result(s) for s in listed], now, with_mods=False)

    assert await hosting.enrich(conn, None, {"1.1.1.1", "2.2.2.2"}) == 2
    assert await hosting.enrich(conn, None, {"1.1.1.1", "2.2.2.2"}) == 0     # cached
    assert sorted(calls) == ["1.1.1.1", "2.2.2.2"]
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), asn, provider, provider_kind, country FROM ip_info ORDER BY ip")
        assert cur.fetchall() == [("1.1.1.1", 16276, "OVHcloud", "datacentre", "FR"),
                                  ("2.2.2.2", 64500, "Host Havoc", "game_host", "DE")]
    h = status.collect()["hosting"]
    assert h["coverage"] == {"servers": 2, "looked_up": 2, "provider_known": 2}
    assert {p["provider"] for p in h["providers"]} == {"OVHcloud", "Host Havoc"}

    monkeypatch.setattr(config, "IPINFO_TOKEN", "")
    assert await hosting.enrich(conn, None, {"9.9.9.9"}) == 0                 # no token: skipped



def test_rejudge_applies_rule_changes(conn):
    from launcherdb import db, playerlist
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with conn.cursor() as cur:
        sid = db.upsert_server(cur, "dayz", "1.1.1.1", 27016, 2302, None, "x", "enoch", "1.28.1", now, True)
        # stored under the old name-based rule: 40 unnamed entries for a claim of 42 -> "fake"
        cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players,
                       online, list_count, list_named, list_zero_time, list_same_time, list_verdict)
                       VALUES (%s, %s, 0, 42, 60, true, 40, 0, 0, 3, 'fake')""", (sid, now))
    conn.commit()
    assert playerlist.rejudge(conn) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT list_verdict FROM player_checks")
        assert cur.fetchone()[0] == "confirmed"
