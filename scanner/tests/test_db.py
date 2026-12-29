import asyncio
"""Database round trip. Runs only when TEST_DATABASE_URL points at an empty test database."""
import datetime as dt
from collections import Counter
import sys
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
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public; DROP SCHEMA IF EXISTS rust CASCADE; DROP SCHEMA IF EXISTS sdtd CASCADE; DROP SCHEMA IF EXISTS scum CASCADE;")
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
        cur.execute("SELECT mod_id, load_order FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists)) ORDER BY load_order")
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

    # Japanese kept; the Chinese one is asked only to count it (it says 0 players: not genuine)
    assert sorted(queried) == ["1.1.1.1", "2.2.2.2", "3.3.3.3"]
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
            return [Player("", 0, 300.0 + i * 61) for i in range(56)]     # real DayZ lists are blank
        return []                                       # faked count: empty list

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_players", fake_players)
    await scan.light_check()

    assert sorted(asked) == ["1.1.1.1", "2.2.2.2", "3.3.3.3"]   # every server with players
    with conn.cursor() as cur:
        cur.execute("""SELECT host(v.ip), c.list_verdict, c.list_named, s.players_peak, v.trust_score
                       FROM player_checks c JOIN servers v ON v.id = c.server_id
                       JOIN server_snapshots s ON s.server_id = v.id ORDER BY v.ip""")
        assert cur.fetchall() == [("1.1.1.1", "confirmed", 0, 58, 100),
                                  ("2.2.2.2", "fake", 0, 0, 100 - 45),
                                  ("3.3.3.3", None, 0, 10, 100)]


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


def test_network_level_fake_detection(conn, monkeypatch):
    from launcherdb import a2s, analysis, config, networks, steam
    from launcherdb.scan import Result, _write_results

    def ls(ip, port, players, name):
        return steam.ListedServer(ip, port, port - 1, None, name, "enoch", "1.30.1", players, 60, "")

    def info(players, name):
        return a2s.ServerInfo(name, "enoch", "dayz", "DayZ", 0, players, 60, 0, "d", "l", False, True, "1.30.1")

    # network 1 (AS64501): 120 empty servers, but one of them has real players
    # network 2 (AS64502): 120 servers, 30 with players (a real host)
    # network 3 (AS64503): 50 empty servers (too small to judge)
    fleet = []
    for i in range(120):
        fleet.append(("10.1.%d.%d" % (i // 100, i % 100), 64501, 7 if i == 0 else 0, f"Ghost {i}"))
        fleet.append(("10.2.%d.%d" % (i // 100, i % 100), 64502, 5 if i < 30 else 0, f"Host {i}"))
    fleet += [("10.3.0.%d" % i, 64503, 0, f"Small {i}") for i in range(50)]

    with conn.cursor() as cur:
        for ip, asn, _, _ in fleet:
            cur.execute("INSERT INTO ip_info (ip, asn, as_name) VALUES (%s, %s, %s)", (ip, asn, f"Net {asn}"))
    conn.commit()

    base = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=13)

    def run_checks(n, start, fleet):
        for k in range(n):
            t = start + dt.timedelta(hours=2 * k)
            _write_results(conn, [Result(ls(ip, 27016, p, name), info(p, name)) for ip, _, p, name in fleet],
                           t, with_mods=False)

    # too few checks: nothing flagged yet
    run_checks(3, base, fleet)
    assert networks.evaluate(conn)["networks_flagged"] == 0

    run_checks(3, base + dt.timedelta(hours=6), fleet)
    summary = networks.evaluate(conn)
    assert summary["networks_flagged"] == 1 and summary["servers_excluded"] == 119

    with conn.cursor() as cur:
        cur.execute("""SELECT i.asn, count(*) FILTER (WHERE s.excluded = 'fake_network'),
                              count(*) FILTER (WHERE s.excluded IS NULL)
                       FROM servers s JOIN ip_info i ON i.ip = s.ip GROUP BY 1 ORDER BY 1""")
        assert cur.fetchall() == [(64501, 119, 1), (64502, 0, 120), (64503, 0, 50)]
        cur.execute("SELECT asn, servers, active_servers, flagged FROM fake_networks")
        assert cur.fetchall() == [(64501, 120, 1, True)]

    analysis.run(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT trust_reasons FROM servers WHERE ip = '10.1.0.0'")
        assert "on_fake_network" in {r["code"] for r in cur.fetchone()[0]}

    # a manual 'genuine' override is never hidden
    with conn.cursor() as cur:
        cur.execute("UPDATE servers SET override = 'genuine' WHERE ip = '10.1.0.5'")
    conn.commit()
    assert networks.evaluate(conn)["servers_restored"] == 1

    # the network comes alive: 20 servers get players -> unflagged, everything restored
    alive = [(ip, asn, 4 if asn == 64501 and int(ip.split(".")[-1]) < 20 and ip.startswith("10.1.0.") else p, n)
             for ip, asn, p, n in fleet]
    run_checks(1, base + dt.timedelta(hours=12, minutes=30), alive)
    summary = networks.evaluate(conn)
    assert summary["networks_flagged"] == 0 and summary["servers_restored"] == 118
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM servers WHERE excluded = 'fake_network'")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT flagged FROM fake_networks WHERE asn = 64501")
        assert cur.fetchone()[0] is False

    # allowlisted networks are never flagged
    monkeypatch.setattr(config, "NETWORK_ALLOWLIST", {64503})
    monkeypatch.setattr(config, "NETWORK_MIN_SERVERS", 40)
    networks.evaluate(conn)
    assert 64503 not in networks.flagged_asns(conn)


@pytest.mark.asyncio
async def test_rdap_lookup_caches_whole_blocks(conn, monkeypatch):
    from launcherdb import config, hosting, rdap, status, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "RDAP_DELAY", 0)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ips = ["185.125.216.10", "185.125.216.11", "185.125.216.12", "64.188.98.203", "77.77.77.77"]
    _write_results(conn, [Result(steam.ListedServer(ip, 27016, 2302, None, f"S{ip}", "enoch", "1.30.1", 2, 60, ""))
                          for ip in ips], now, with_mods=False)
    with conn.cursor() as cur:
        for ip in ips:
            cur.execute("INSERT INTO ip_info (ip, asn, as_name, as_domain) VALUES (%s, 16276, 'OVH SAS', 'ovh.net')", (ip,))
    conn.commit()

    async def fake_bootstrap(client):
        return rdap.bootstrap_table({"services": [[["185.0.0.0/8"], ["https://ripe/"]],
                                                  [["64.0.0.0/8"], ["https://arin/"]],
                                                  [["77.0.0.0/8"], ["https://slow/"]]]})
    calls = []

    async def fake_fetch(client, base, ip):
        calls.append(ip)
        if base == "https://slow/":
            return 429, None
        if ip.startswith("185."):
            return 200, {"handle": "B1", "startAddress": "185.125.216.0", "endAddress": "185.125.216.255",
                         "name": "GH-NET", "entities": [{"roles": ["registrant"],
                         "vcardArray": ["vcard", [["fn", {}, "text", "Pingperfect Ltd"]]]}]}
        return 404, None

    monkeypatch.setattr(rdap, "_load_bootstrap", fake_bootstrap)
    monkeypatch.setattr(rdap, "_fetch", fake_fetch)
    monkeypatch.setattr(config, "RDAP_CONCURRENCY", 1)

    out = await rdap.enrich(conn, None, set(ips))
    assert out["looked_up"] == 1 and out["from_cache"] == 2 and out["not_found"] == 1
    assert sum(1 for c in calls if c.startswith("185.")) == 1        # one lookup for the whole block
    hosting.remap(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), block_handle, provider FROM ip_info ORDER BY ip")
        rows = cur.fetchall()
    assert rows[0][0] == "64.188.98.203" and rows[0][1] is None and rows[0][2] == "OVHcloud"
    assert rows[1][0] == "77.77.77.77" and rows[1][1] is None          # rate-limited: try again later
    assert all(r[1] == "B1" and r[2] == "Pingperfect" for r in rows[2:5])

    # second run: nothing new except the rate-limited one
    calls.clear()
    out = await rdap.enrich(conn, None, set(ips))
    assert calls == ["77.77.77.77"]

    h = status.collect()["hosting"]
    assert h["block_coverage"]["blocks_cached"] == 1
    assert h["reseller_candidates"][0]["block_holder"] == "Pingperfect Ltd"


def test_restarts_names_mod_history_and_totals(conn):
    """Restart detection and schedule, reply times, Discord / wipe from names, mod history,
    and permanent per-check totals."""
    from launcherdb import a2s, db, playerlist, restarts, steam, totals
    from launcherdb.a2s import Player
    from launcherdb.scan import Result, _write_results

    listed = steam.ListedServer("9.9.9.9", 27016, 2302, "99", "Deer Isle | WIPE 05.12 | discord.gg/AbC12",
                                "deerisle", "1.30", 20, 60, "battleye,privHive,mod")
    other = steam.ListedServer("9.9.9.10", 27016, 2302, "98", "Deer Isle 2 | Fresh wipe | discord.gg/AbC12",
                               "deerisle", "1.30", 0, 60, "battleye,privHive,mod")
    t0 = dt.datetime(2026, 12, 1, 0, 37, tzinfo=dt.timezone.utc)
    # restarts every 4 hours at 02:00, 06:00, ... UTC; checks every 2 hours at :37
    for k in range(48):
        t = t0 + dt.timedelta(hours=2 * k)
        since_restart = ((t.hour - 2) % 4) * 3600 + 37 * 60      # 37 min or 2h37 after a restart
        players = [Player("", 0, since_restart - 240 - i * 30) for i in range(8)]   # rejoined together
        players += [Player("", 0, 600.0 + i * 400) for i in range(6) if 600 + i * 400 < since_restart - 300]
        info = a2s.ServerInfo(listed.name, "deerisle", "dayz", "DayZ", 0, len(players), 60, 0, "d", "l",
                              False, True, "1.30", keywords="battleye,privHive,mod", rtt_ms=40 + k % 3)
        r = Result(listed, info)
        r.plist = playerlist.ListSummary.of(players)
        _write_results(conn, [r, Result(other)], t, with_mods=False)
    now = t0 + dt.timedelta(hours=96)
    restarts.run(conn, now, lookback_hours=24 * 7)
    nt = restarts.next_restart(240, 120, dt.datetime(2026, 12, 9, 7, 30, tzinfo=dt.timezone.utc))
    assert nt == dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.timezone.utc)

    db.save_workshop_items(conn, [steam.WorkshopItem(1559212036, "public", title="CF", subscribers=10,
                                                     updated_at=1765000000)])
    db.save_workshop_items(conn, [steam.WorkshopItem(1559212036, "public", title="CF", subscribers=12,
                                                     updated_at=1765090000)])
    assert totals.backfill(conn) == 0   # fewer than 100 servers per check: not treated as a check
    assert totals.record(conn, t0) == 3   # community only: overall, its map, its country

    with conn.cursor() as cur:
        cur.execute("""SELECT restart_every_min, restart_at_min FROM servers WHERE ip = '9.9.9.9'""")
        every, at = cur.fetchone()
        assert every == 240 and 115 <= at <= 130            # every 4h from ~02:00 UTC (a few min late)
        cur.execute("SELECT count(*) FROM server_restarts WHERE kind = 'sessions'")
        assert cur.fetchone()[0] >= 20
        cur.execute("""SELECT discord, wipe_date, fresh_wipe_since FROM servers ORDER BY ip""")
        rows = cur.fetchall()
        assert rows[0][:2] == ("discord.gg/AbC12", dt.date(2026, 12, 5))
        assert rows[1][0] == "discord.gg/AbC12" and rows[1][2] == t0.date()
        cur.execute("SELECT source, count(*) FROM server_wipes GROUP BY 1 ORDER BY 1")
        assert cur.fetchall() == [("claim", 1), ("dated", 1)]
        cur.execute("""SELECT rtt_ms_min, rtt_ms_max, rtt_checks FROM server_snapshots s
                       JOIN servers v ON v.id = s.server_id WHERE v.ip = '9.9.9.9' AND date = '2026-12-01'""")
        assert cur.fetchone() == (40, 42, 12)
        cur.execute("SELECT count(*), max(subscribers) FROM mod_daily")
        assert cur.fetchone() == (1, 12)
        cur.execute("SELECT count(*) FROM mod_updates")
        assert cur.fetchone()[0] == 2
        cur.execute("""SELECT kind, dim, value, servers, answered, players FROM check_totals
                       WHERE checked_at = %s ORDER BY dim, value""", (t0,))
        tot = cur.fetchall()
        assert ("community", "all", "", 2, 1, 14) in tot
        assert ("community", "map", "Deer Isle", 2, 1, 14) in tot
    from launcherdb import status
    h = status.collect()["history"]
    assert {"restarts", "names", "mod_history", "check_totals", "reply_times"} <= set(h)


@pytest.mark.asyncio
async def test_history_imports_with_fake_sites(conn, monkeypatch):
    """BattleMetrics matching and history, Workshop change notes, against stand-in sites."""
    import httpx

    from launcherdb import a2s, analysis, battlemetrics, config, steam, workshop_history
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "BM_PER_MINUTE", 100000)
    monkeypatch.setattr(config, "CHANGELOG_DELAY", 0)

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    busy = steam.ListedServer("7.7.7.7", 27016, 2302, "77", "Busy", "chernarusplus", "1.30", 40, 60, "mod")
    empty = steam.ListedServer("7.7.7.8", 27016, 2302, "78", "Empty", "chernarusplus", "1.30", 0, 60, "mod")
    info = a2s.ServerInfo("Busy", "chernarusplus", "dayz", "DayZ", 0, 40, 60, 0, "d", "l", False, True, "1.30")
    _write_results(conn, [Result(busy, info, [(1559212036, "CF")], "a2s"), Result(empty)], now, with_mods=True)
    analysis.run(conn, now)

    def handler(request: httpx.Request) -> httpx.Response:
        u = request.url
        if u.host == "api.battlemetrics.com":
            if u.path == "/servers" and "key" not in str(u.query):
                return httpx.Response(200, json={"data": [
                    {"id": "111", "attributes": {"ip": "7.7.7.7", "port": 2302, "portQuery": 27016, "players": 40,
                                                 "rank": 12, "createdAt": "2025-01-05T00:00:00.000Z"}}],
                    "links": {"next": "https://api.battlemetrics.com/servers?page%5Bkey%5D=x"}})
            if u.path == "/servers":
                return httpx.Response(200, json={"data": [
                    {"id": "222", "attributes": {"ip": "9.9.9.9", "port": 1, "players": 0}}], "links": {}})
            if u.path.endswith("/player-count-history"):
                return httpx.Response(200, json={"data": [
                    {"type": "dataPoint", "attributes": {"timestamp": "2026-11-01T00:00:00Z", "value": 33.0,
                                                         "min": 5, "max": 58}}]})
            if u.path.endswith("/relationships/downtime"):
                return httpx.Response(200, json={"data": [
                    {"type": "dataPoint", "attributes": {"timestamp": "2026-11-01T00:00:00Z", "value": 600}}]})
        if u.host == "steamcommunity.com":
            return httpx.Response(200, text='<p id="1760336793">x</p><p id="1739954280">y</p>'
                                            "Showing 1-2 of 2 entries")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        w = await workshop_history.backfill(conn, client)
        b = await battlemetrics.backfill(conn, client)
    assert w["mods"] == 1 and w["dates_added"] == 2
    assert {k: b[k] for k in ("candidates", "matched", "imported", "points", "requests", "auth_needed")} == \
        {"candidates": 1, "matched": 1, "imported": 1, "points": 3, "requests": 5, "auth_needed": False}
    with conn.cursor() as cur:
        cur.execute("SELECT bm_id, bm_rank, bm_first_seen::date, bm_backfilled_at IS NOT NULL FROM servers "
                    "WHERE ip = '7.7.7.7'")
        assert cur.fetchone() == ("111", 12, dt.date(2025, 1, 5), True)
        cur.execute("SELECT metric, resolution, value FROM bm_history ORDER BY 1, 2")
        assert cur.fetchall() == [("downtime", 1440, 600.0), ("players", 60, 33.0), ("players", 1440, 33.0)]
        cur.execute("SELECT count(*) FROM mod_updates WHERE source = 'changelog'")
        assert cur.fetchone()[0] == 2
    # a second run has nothing left to do
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await workshop_history.backfill(conn, client))["mods"] == 0
        assert (await battlemetrics.backfill(conn, client))["candidates"] == 0
    from launcherdb import status
    assert status.collect()["history"]["imports"]["bm_imported"] == 1


@pytest.mark.asyncio
async def test_changelog_backs_off_and_retries(conn, monkeypatch):
    import httpx

    from launcherdb import config, steam, workshop_history
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "CHANGELOG_DELAY", 0)
    monkeypatch.setattr(workshop_history, "BACKOFF", 0)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    srv = steam.ListedServer("6.6.6.6", 27016, 2302, "66", "S", "enoch", "1.30", 3, 60, "mod")
    _write_results(conn, [Result(srv, None, [(1, "A"), (2, "B")], "a2s")], now, with_mods=True)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 2:
            return httpx.Response(429)
        return httpx.Response(200, text=f'<p id="{1760000000 + len(calls)}">x</p> Showing 1-1 of 1 entries')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        w = await workshop_history.backfill(conn, client)
    assert w["mods"] == 2 and w["stopped"] is None and len(calls) == 3   # the refused page was asked again


@pytest.mark.asyncio
async def test_changelog_page_budget(conn, monkeypatch):
    import httpx

    from launcherdb import config, steam, workshop_history
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "CHANGELOG_DELAY", 0)
    monkeypatch.setattr(config, "CHANGELOG_PAGES_PER_RUN", 2)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    srv = steam.ListedServer("6.6.6.7", 27016, 2302, "67", "S", "enoch", "1.30", 3, 60, "mod")
    _write_results(conn, [Result(srv, None, [(1, "A"), (2, "B"), (3, "C")], "a2s")], now, with_mods=True)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text='<p id="1760000000">x</p> Showing 1-1 of 1 entries'))
    async with httpx.AsyncClient(transport=transport) as client:
        w = await workshop_history.backfill(conn, client)
        assert w["mods"] == 2 and w["stopped"].startswith("page budget")
        assert (await workshop_history.backfill(conn, client))["mods"] == 1   # the rest next run



@pytest.mark.asyncio
async def test_bm_rejected_range_is_shortened(conn, monkeypatch):
    import httpx

    from launcherdb import a2s, analysis, battlemetrics, config, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "BM_PER_MINUTE", 100000)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    busy = steam.ListedServer("8.8.4.4", 27016, 2302, "84", "Busy", "enoch", "1.30", 20, 60, "mod")
    info = a2s.ServerInfo("Busy", "enoch", "dayz", "DayZ", 0, 20, 60, 0, "d", "l", False, True, "1.30")
    _write_results(conn, [Result(busy, info)], now, with_mods=False)
    analysis.run(conn, now)
    asked = []

    def handler(request):
        u = request.url
        if u.path == "/servers":
            return httpx.Response(200, json={"data": [{"id": "5", "attributes": {
                "ip": "8.8.4.4", "port": 2302, "portQuery": 27016, "players": 20}}], "links": {}})
        start = dt.datetime.fromisoformat(u.params["start"].replace("Z", "+00:00"))
        days = round((now - start).total_seconds() / 86400)
        asked.append((u.path.rsplit("/", 1)[-1], u.params["resolution"], days))
        if u.path.endswith("downtime"):
            return httpx.Response(400, json={"errors": [{"detail": "no"}]})       # never accepted
        if u.params["resolution"] == "1440" and days > 45:
            return httpx.Response(400, json={"errors": [{"detail": "range too long"}]})
        return httpx.Response(200, json={"data": [{"type": "dataPoint", "attributes": {
            "timestamp": "2026-12-01T00:00:00Z", "value": 9}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        b = await battlemetrics.backfill(conn, client, now)
    assert b["imported"] == 1 and b["points"] == 2
    assert b["days_used"] == {"players/60": 30, "players/1440": 45}
    assert b["skipped_series"] == ["downtime/1440"]
    assert ("player-count-history", "1440", 90) in asked and ("player-count-history", "1440", 45) in asked



@pytest.mark.asyncio
async def test_bm_client_retries_timeouts(monkeypatch):
    import httpx

    from launcherdb import battlemetrics, config
    monkeypatch.setattr(config, "BM_PER_MINUTE", 100000)
    monkeypatch.setattr(battlemetrics.asyncio, "sleep", _no_sleep)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await battlemetrics._Client(client).get("/servers") == {"data": []}
    assert len(calls) == 3


async def _no_sleep(_s):
    return None


@pytest.mark.asyncio
async def test_bm_search_finds_servers_the_list_missed(conn, monkeypatch):
    import httpx

    from launcherdb import a2s, analysis, battlemetrics, config, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "BM_PER_MINUTE", 100000)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    rows = []
    for ip, qp in (("5.5.5.5", 27016), ("5.5.5.5", 27017), ("5.5.5.6", 27016), ("5.5.5.7", 27016)):
        ls = steam.ListedServer(ip, qp, qp - 24714, ip + str(qp), f"S {ip}:{qp}", "enoch", "1.30", 10, 60, "mod")
        info = a2s.ServerInfo(ls.name, "enoch", "dayz", "DayZ", 0, 10, 60, 0, "d", "l", False, True, "1.30")
        rows.append(Result(ls, info))
    _write_results(conn, rows, now, with_mods=False)
    analysis.run(conn, now)
    searches = []

    def srv(i, ip, port, qport):
        return {"id": str(i), "attributes": {"ip": ip, "port": port, "portQuery": qport, "players": 10}}

    def handler(request):
        u = request.url
        if u.path == "/servers":
            q = u.params.get("filter[search]")
            if q is None:                                  # the DayZ list: matches nothing
                return httpx.Response(200, json={"data": [srv(9, "1.1.1.1", 1, 2)], "links": {}})
            searches.append(q)
            if q == "5.5.5.5":                             # one IP search finds both servers on it
                return httpx.Response(200, json={"data": [srv(1, "5.5.5.5", 2302, 27016),
                                                          srv(2, "5.5.5.5", 2303, 27017),
                                                          srv(3, "5.5.5.5", 9999, 9998)]})
            if q == "5.5.5.6:2302":                        # found only by address search (game port)
                return httpx.Response(200, json={"data": [srv(4, "5.5.5.6", 2302, 27016)]})
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        b = await battlemetrics.backfill(conn, client, now)
        assert b["matched"] == 3 and b["found_by_search"] == 3
        assert sorted(searches) == ["5.5.5.5", "5.5.5.6", "5.5.5.6:2302", "5.5.5.7", "5.5.5.7:2302"]
        searches.clear()
        await battlemetrics.backfill(conn, client, now)   # 5.5.5.7 was searched: not again for 7 days
        assert searches == []
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), query_port, bm_id FROM servers ORDER BY ip, query_port")
        assert cur.fetchall() == [("5.5.5.5", 27016, "1"), ("5.5.5.5", 27017, "2"),
                                  ("5.5.5.6", 27016, "4"), ("5.5.5.7", 27016, None)]



@pytest.mark.asyncio
async def test_rust_check_goes_to_its_own_schema(conn, monkeypatch):
    """A Rust scanner writes only to the rust schema; DayZ tables stay untouched."""
    from launcherdb import a2s, config, db, scan, status, steam
    monkeypatch.setattr(config, "GAME", "rust")
    monkeypatch.setattr(config, "IS_DAYZ", False)
    monkeypatch.setattr(config, "APP_ID", 252490)
    monkeypatch.setattr(config, "DB_SCHEMA", "rust")
    monkeypatch.setattr(config, "BM_GAME", "rust")
    monkeypatch.setattr(scan, "GAME", "rust")
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    rc = db.connect()
    db.init_schema(rc)
    db.init_schema(rc)

    kw = "mp200,cp150,ptrak,qp12,v2581,^w^v,^y^z,EU,stok,born1765270800,gmvanilla,cs123"
    listed = [steam.ListedServer("4.4.4.4", 28017, 28015, "44", "Rusty EU Weekly | discord.gg/rusty",
                                 "Procedural Map", "2581", 150, 200, kw),
              steam.ListedServer("4.4.4.5", 28017, 28015, "45", "[EU] Facepunch 1", "Procedural Map", "2581",
                                 90, 200, "mp200,cp90,qp0,v2581,^m^v,EU,stok,born1764806400,gmvanilla")]
    rules_asked = []

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        ls = next(x for x in listed if x.ip == host)
        return a2s.ServerInfo(ls.name, "Procedural Map", "rust", "Rust", 0, ls.players, 200, 0, "d", "w",
                              False, True, "2581", game_port=28015, keywords=ls.gametype, rtt_ms=30)

    async def fake_rules(*a, **k):
        rules_asked.append(a)
        raise AssertionError("Rust has no mod lists")

    async def no_players(host, port, timeout=2.5):
        raise a2s.A2SError("no list")

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_rules", fake_rules)
    monkeypatch.setattr(a2s, "query_players", no_players)
    await scan.full_scan()
    assert rules_asked == []

    with rc.cursor() as cur:
        cur.execute("""SELECT game, current_name, map_name, is_official, tags, wipe_date, wiped_at, discord,
                              trust_score IS NOT NULL
                       FROM servers ORDER BY ip""")
        rows = cur.fetchall()
        assert rows[0][:5] == ("rust", "Rusty EU Weekly | discord.gg/rusty", "Procedural Map", False,
                               ["weekly", "vanilla", "carbon", "modded", "EU", "gm:vanilla"])
        assert rows[0][5] == dt.date(2025, 12, 9) and rows[0][6].year == 2025
        assert rows[0][7] == "discord.gg/rusty" and rows[0][8]
        assert rows[1][3] is True                                   # Facepunch official by name
        cur.execute("SELECT source FROM server_wipes")
        assert {r[0] for r in cur.fetchall()} == {"born"}
        cur.execute("SELECT queue FROM player_checks ORDER BY server_id")
        assert [r[0] for r in cur.fetchall()] == [12, 0]
        cur.execute("SELECT kind, error FROM scan_runs")
        assert cur.fetchall() == [("full", None)]
        cur.execute("SELECT count(*) FROM check_totals")
        assert cur.fetchone()[0] > 0
    with conn.cursor() as cur:                                    # the DayZ (public) tables
        cur.execute("SELECT count(*) FROM public.servers")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM public.scan_runs")
        assert cur.fetchone()[0] == 0
    assert status.collect()["game"] == "rust"
    rc.close()



@pytest.mark.asyncio
async def test_7dtd_check_reads_settings_into_its_own_schema(conn, monkeypatch):
    from launcherdb import a2s, config, current, db, scan, steam
    for k, v in {"GAME": "7dtd", "IS_DAYZ": False, "IS_RUST": False, "IS_SDTD": True, "IS_SCUM": False,
                 "WANTS_SETTINGS": True, "APP_ID": 251570,
                 "DB_SCHEMA": "sdtd", "BM_GAME": "7dtd", "QUERY_RATE": 0}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(scan, "GAME", "7dtd")
    sc = db.connect()
    db.init_schema(sc)
    listed = [steam.ListedServer("3.3.3.3", 26900, 26900, "33", "Horde Night PvE", "Navezgane", "V 2.4", 12, 16, ""),
              steam.ListedServer("3.3.3.4", 26900, 26900, "34", "Quiet", "Pregen08k02", "V 2.4", 0, 8, "")]
    rules = {"3.3.3.3": [(b"ServerDescription", b"Join discord.gg/horde"), (b"Region", b"Europe"),
                         (b"Language", b"English"), (b"GameDifficulty", b"3"), (b"PlayerKillingMode", b"0"),
                         (b"EACEnabled", b"True"), (b"CurrentServerTime", b"480000")],
             "3.3.3.4": [(b"Language", b"Deutsch")]}

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        ls = next(x for x in listed if x.ip == host)
        return a2s.ServerInfo(ls.name, ls.map, "7DTD", "7 Days To Die", 0, ls.players, ls.max_players, 0, "d", "w",
                              False, True, "V 2.4", game_port=26900, rtt_ms=25)

    async def fake_rules(host, port, timeout=2.5):
        return rules[host]

    async def no_players(host, port, timeout=2.5):
        raise a2s.A2SError("none")

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_rules", fake_rules)
    monkeypatch.setattr(a2s, "query_players", no_players)
    await scan.full_scan()
    with sc.cursor() as cur:
        cur.execute("SELECT game, map_name, tags, discord, is_official, settings->>'Region' FROM servers ORDER BY ip")
        rows = cur.fetchall()
        assert rows[0] == ("7dtd", "Navezgane", ["language:english", "region:europe", "difficulty:3",
                                                 "pvp:no_killing", "eac"], "discord.gg/horde", False, "Europe")
        assert rows[1][2] == ["language:deutsch"]
        cur.execute("SELECT count(*), max(settings->>'Language') FROM server_current")
        assert cur.fetchone() == (2, "English")
        cur.execute("SELECT count(*) FROM mods")
        assert cur.fetchone()[0] == 0                           # no Workshop for 7DTD
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.servers")
        assert cur.fetchone()[0] == 0
    sc.close()


@pytest.mark.asyncio
async def test_scum_check_reads_the_master_list_into_its_own_schema(conn, monkeypatch):
    from launcherdb import a2s, config, db, scan, scum_master
    from tests.test_scum_master import record, reply
    for k, v in {"GAME": "scum", "IS_DAYZ": False, "IS_RUST": False, "IS_SDTD": False, "IS_SCUM": True,
                 "WANTS_SETTINGS": True, "APP_ID": 513710, "DB_SCHEMA": "scum", "BM_GAME": "scum",
                 "QUERY_RATE": 0, "SCUM_MASTER_SERVERS": ["proxy:405"]}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(scan, "GAME", "scum")
    sc = db.connect()
    db.init_schema(sc)
    blob = reply(record(b"SCUM Server Official Beginner #1 - Europe", True, 20098, 40, 64, (4, 4, 4, 4), cls=0),
                 record(b"[EU] Wasteland | PVE | x3 Loot | discord.gg/wl", False, 7777, 55, 128, (4, 4, 4, 5), flags=98))

    async def ask(host, port, timeout):
        return blob

    async def no_a2s(*a, **k):
        raise AssertionError("SCUM must not be queried with A2S")

    async def no_steam_total(client):
        return None

    monkeypatch.setattr(scum_master, "_ask", ask)
    monkeypatch.setattr(a2s, "query_info", no_a2s)
    monkeypatch.setattr(a2s, "query_rules", no_a2s)
    monkeypatch.setattr(a2s, "query_players", no_a2s)
    monkeypatch.setattr(scan.steam, "get_current_players", no_steam_total)
    await scan.full_scan()
    with sc.cursor() as cur:
        cur.execute("SELECT game, is_official, tags, discord, settings->>'server_class', version FROM servers ORDER BY ip")
        rows = cur.fetchall()
        assert rows[0] == ("scum", True, ["beginner", "playstyle:2"], None, "0", "1.3.4.0.160241")
        assert rows[1] == ("scum", False, ["pve", "loot:x3", "playstyle:2"], "discord.gg/wl", "1", "1.3.4.0.160241")
        cur.execute("SELECT count(*), sum(players) FROM server_current")
        assert cur.fetchone() == (2, 95)
        cur.execute("SELECT servers_listed, servers_answered FROM scan_runs WHERE kind = 'full'")
        assert cur.fetchone() == (2, 2)
        cur.execute("SELECT array_agg(password ORDER BY ip) FROM server_current")
        assert cur.fetchone()[0] == [False, True]
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.servers")
        assert cur.fetchone()[0] == 0

    # Data from before the lock was read: every server stored as open. Corrected without false changes.
    from launcherdb import current, scum_cleanup
    with sc.cursor() as cur:
        cur.execute("""UPDATE server_state SET state = state || '{"password": false}'""")
        cur.execute("UPDATE server_snapshots SET password = false")
    sc.commit()
    scum_cleanup.fix_passwords_once(sc)
    current.refresh(sc)
    with sc.cursor() as cur:
        cur.execute("SELECT array_agg(password ORDER BY ip) FROM server_current")
        assert cur.fetchone()[0] == [False, True]            # right before the next check, from the stored flags
    monkeypatch.setattr(scum_master, "_seen", scum_master.collections.deque(maxlen=6))
    monkeypatch.setattr(scum_master, "_load_seen", lambda: None)
    await scan.full_scan()
    with sc.cursor() as cur:
        cur.execute("SELECT count(*) FROM server_changes WHERE field = 'password'")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM server_state WHERE state ? 'password'")
        assert cur.fetchone()[0] == 2
        cur.execute("""UPDATE server_state SET state = state || '{"password": false}'""")
    sc.commit()
    scum_cleanup.fix_passwords_once(sc)                      # runs once only
    with sc.cursor() as cur:
        cur.execute("SELECT count(*) FROM server_state WHERE state ? 'password'")
        assert cur.fetchone()[0] == 2
    sc.close()


def test_status_summary_storage_and_backups(conn, tmp_path, monkeypatch, caplog):
    import logging
    from launcherdb import config, status
    (tmp_path / "launcherdb-2026-12-09.sql.gz").write_bytes(b"x" * 2048)
    (tmp_path / "launcherdb-2026-12-10.sql.gz").write_bytes(b"x" * 4096)
    (tmp_path / "last-backup.txt").write_text("2026-12-10T03:30Z ok launcherdb-2026-12-10.sql.gz 1 MB\n")
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path))
    s = status.summary()
    b = s["storage"]["backups"]
    assert b["count"] == 2 and b["newest"][0]["file"] == "launcherdb-2026-12-10.sql.gz"
    assert b["last_backup"].endswith("1 MB") and "offsite_last" not in b
    assert s["storage"]["database_mb"] >= 0 and any(t["table"] == "servers" for t in s["storage"]["biggest_tables_mb"])
    with caplog.at_level(logging.INFO):
        status.log_status()
        status.log_status(full=True)
    lines = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("LAUNCHERDB_SUMMARY_DAYZ {") and len(m) < 5000 for m in lines)
    assert any(m.startswith("LAUNCHERDB_STATUS {") and '"storage"' in m for m in lines)


def test_names_reparsed_once_per_parser_version_and_7dtd_labels(conn, monkeypatch):
    from launcherdb import db, main, names
    assert db.meta_get(conn, "names_version") is None
    main._history_catch_up(conn)
    assert db.meta_get(conn, "names_version") == names.PARSER_VERSION
    calls = []
    monkeypatch.setattr(db, "refresh_names", lambda c, d: calls.append(1) or 0)
    main._history_catch_up(conn)
    assert calls == []                                   # same version: not re-read
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('7dtd', '9.9.9.9', 26900, now(), now())""")
    conn.commit()
    assert db.label_unknown_community(conn) == 1 and db.label_unknown_community(conn) == 0



@pytest.mark.asyncio
async def test_light_checks_keep_mod_lists_dlc_and_hashes_fresh(conn, monkeypatch):
    from launcherdb import a2s, config, current, dayz_rules, scan, steam
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    listed = [steam.ListedServer("1.1.1.1", 27016, 2302, "1", "Busy", "enoch", "1.30.1", 8, 60, "battleye,mod"),
              steam.ListedServer("2.2.2.2", 27016, 2302, "2", "Empty", "enoch", "1.30.1", 0, 60, "mod")]
    lists = {"1.1.1.1": [(1559212036, "CF", 111), (1564026768, "COT", 222), (1151700, "Livonia DLC", 0, True)]}
    asked = []

    async def fake_list(client):
        return listed

    async def fake_info(host, port, timeout=2.5):
        ls = next(x for x in listed if x.ip == host)
        return a2s.ServerInfo(ls.name, "enoch", "dayz", "DayZ", 0, ls.players, 60, 0, "d", "l", False, True,
                              "1.30.1", keywords=ls.gametype + ",12:30")

    async def fake_rules(host, port, timeout=2.5):
        asked.append(host)
        return dayz_rules.encode_for_tests(3, lists[host])

    fetched = []

    async def fake_details(client, ids):
        fetched.extend(ids)
        return [steam.WorkshopItem(i, "public", title=f"Mod {i}", file_size=1000 + i, updated_at=1700000000,
                                   preview_url=f"https://img/{i}.jpg") for i in ids]

    monkeypatch.setattr(steam, "get_server_list", fake_list)
    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_rules", fake_rules)
    monkeypatch.setattr(steam, "get_workshop_details", fake_details)
    await scan.light_check()
    assert asked == ["1.1.1.1"]                       # only the server with players
    with conn.cursor() as cur:
        cur.execute("""SELECT mod_ids, mod_hashes, dlcs, mods_source, mods_changed_at = mods_checked_at,
                              last_populated IS NOT NULL FROM servers WHERE ip = '1.1.1.1'""")
        assert cur.fetchone() == ([1559212036, 1564026768], [111, 222], ["livonia"], "a2s", True, True)
        cur.execute("SELECT count(*) FROM mods WHERE workshop_id = 1151700")
        assert cur.fetchone()[0] == 0                 # DLC isn't a mod
        cur.execute("SELECT mod_ids, dlcs, game_time, battleye, map_raw FROM server_current WHERE name = 'Busy'")
        assert cur.fetchone() == ([1559212036, 1564026768], ["livonia"], "12:30", True, "enoch")
        cur.execute("SELECT preview_url FROM mods WHERE workshop_id = 1559212036")
        assert cur.fetchone()[0] == "https://img/1559212036.jpg"
    assert sorted(fetched) == [1559212036, 1564026768]

    # the admin swaps a mod: today's rows are replaced, the change time moves, details are fresh
    lists["1.1.1.1"] = [(1559212036, "CF", 111), (2545327648, "Dabs", 333)]
    fetched.clear()
    await scan.light_check()
    with conn.cursor() as cur:
        cur.execute("SELECT mod_id FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists)) sm JOIN servers s ON s.id = sm.server_id "
                    "WHERE s.ip = '1.1.1.1' ORDER BY load_order")
        assert [r[0] for r in cur.fetchall()] == [1559212036, 2545327648]
        cur.execute("SELECT mods_changed_at > (SELECT min(started_at) FROM scan_runs) FROM servers WHERE ip = '1.1.1.1'")
        assert cur.fetchone()[0]
    assert fetched == [2545327648]                    # only the new mod needed details


def test_mod_hash_tracking_detects_version_hashes(conn, monkeypatch):
    from launcherdb import db, mod_versions
    monkeypatch.setattr(mod_versions, "MIN_UPDATES", 2)
    t0 = dt.datetime(2026, 12, 11, 16, 37, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        sids = []
        for i in range(3):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('dayz', %s, 27016, now(), now()) RETURNING id""", (f"10.1.0.{i}",))
            sids.append(cur.fetchone()[0])
        for sid in sids:   # mods 1 and 2 at hashes 11 and 22; mod 3 (DZSA list) has no hashes
            db.record_mods(cur, sid, t0, [(1, "A"), (2, "B")], "a2s", [11, 22], [])
    conn.commit()
    assert mod_versions.record(conn, t0, now=t0) == 2
    assert mod_versions.report(conn, now=t0)["verdict"] == "collecting"

    # Both mods update on the Workshop; mod 1's servers report a new hash after restarting, mod 2's don't.
    with conn.cursor() as cur:
        for m in (1, 2):
            cur.execute("INSERT INTO mod_updates (mod_id, updated_at, first_seen) VALUES (%s, %s, %s)",
                        (m, t0 + dt.timedelta(hours=1), t0 + dt.timedelta(hours=1)))
        t1 = t0 + dt.timedelta(hours=4)
        db.record_mods(cur, sids[0], t1, [(1, "A"), (2, "B")], "a2s", [111, 22], [])   # restarted
        for sid in sids[1:]:                                                                # not yet
            db.record_mods(cur, sid, t1, [(1, "A"), (2, "B")], "a2s", [11, 22], [])
    conn.commit()
    mod_versions.record(conn, t1, now=t1)
    rep = mod_versions.report(conn, now=t1, examples=5)
    assert rep["updates_seen"] == 2 and rep["updates_pending"] == 1 and rep["new_hash_after_update"] == 1
    assert rep["mods_with_2_hashes"] == 1 and rep["mods_with_1_hash"] == 1

    later = t0 + dt.timedelta(hours=20)   # mod 2 settles without a new hash: half and half -> unclear
    rep = mod_versions.report(conn, now=later)
    assert rep["updates_settled"] == 2 and rep["no_new_hash_after_update"] == 1 and rep["verdict"] == "unclear"


def test_unchanged_mod_data_is_not_rewritten(conn):
    from launcherdb import db, steam
    item = steam.WorkshopItem(1559212036, "public", title="CF", tags=["Mod"], file_size=500, updated_at=1765000000,
                              subscribers=10, requires=[1564026768])
    db.save_workshop_items(conn, [item])
    t0 = dt.datetime(2026, 12, 12, 10, 37, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.2.0.1', 27016, now(), now()) RETURNING id""")
        sid = cur.fetchone()[0]
        db.record_mods(cur, sid, t0, [(1559212036, "CF"), (1564026768, "COT")], "a2s", [1, 2], [])
    conn.commit()

    def versions():
        with conn.cursor() as cur:
            cur.execute("SELECT xmin::text FROM mods ORDER BY workshop_id")
            m = cur.fetchall()
            cur.execute("SELECT xmin::text FROM server_mod_lists")
            sm = cur.fetchall()
            cur.execute("SELECT xmin::text FROM mod_dependencies")
            dep = cur.fetchall()
            cur.execute("SELECT xmin::text FROM mod_daily")
            return m, sm, dep, cur.fetchall()

    before = versions()
    db.save_workshop_items(conn, [item])                       # same details, fetched again
    with conn.cursor() as cur:                                 # same list, read again
        db.record_mods(cur, sid, t0 + dt.timedelta(hours=2), [(1559212036, "CF"), (1564026768, "COT")], "a2s", [1, 2], [])
    conn.commit()
    assert versions() == before
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM mod_fetches")
        assert cur.fetchone()[0] == 1
        assert db.busy_mods_needing_details(conn, 1.75) == []   # just fetched

    item.file_size = 600                                       # a real change is written
    db.save_workshop_items(conn, [item])
    with conn.cursor() as cur:                                 # and a changed list replaces today's rows
        db.record_mods(cur, sid, t0 + dt.timedelta(hours=4), [(1564026768, "COT"), (1559212036, "CF")], "a2s", [2, 1], [])
        cur.execute("SELECT file_size FROM mods WHERE workshop_id = 1559212036")
        assert cur.fetchone()[0] == 600
        cur.execute("SELECT mod_id FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists)) WHERE server_id = %s ORDER BY load_order", (sid,))
        assert [r[0] for r in cur.fetchall()] == [1564026768, 1559212036]


def test_outdated_mods_after_a_workshop_update(conn):
    from launcherdb import db, mod_versions
    t0 = dt.datetime(2026, 12, 12, 10, 37, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)

    def check(at, lists):
        with conn.cursor() as cur:
            for sid, hashes in lists.items():
                db.record_mods(cur, sid, at, [(1, "A"), (2, "B")], "a2s", hashes, [])
        conn.commit()
        mod_versions.record(conn, at, now=at)
        return mod_versions.refresh_current(conn, at, now=at)

    def state():
        with conn.cursor() as cur:
            cur.execute("SELECT mod_id, basis, hash FROM mod_current ORDER BY mod_id")
            cur_rows = cur.fetchall()
            cur.execute("SELECT id, mods_outdated FROM servers ORDER BY id")
            return cur_rows, dict(cur.fetchall())

    with conn.cursor() as cur:
        sids = []
        for i in range(3):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('dayz', %s, 27016, now(), now()) RETURNING id""", (f"10.3.0.{i}",))
            sids.append(cur.fetchone()[0])
    conn.commit()
    assert check(t0, {s: [11, 22] for s in sids}) == (0, 0)
    assert state()[0] == [(1, "only", 11), (2, "only", 22)]

    with conn.cursor() as cur:   # mod 1 updates at +1h, mod 2 at +3h
        cur.execute("INSERT INTO mods (workshop_id) VALUES (1), (2) ON CONFLICT DO NOTHING")
        cur.execute("INSERT INTO mod_updates (mod_id, updated_at) VALUES (1, %s), (2, %s)", (t0 + h, t0 + 3 * h))
    conn.commit()
    # +4h: server 0 restarted with mod 1's new version; mod 2's update not picked up anywhere yet
    assert check(t0 + 4 * h, {sids[0]: [111, 22], sids[1]: [11, 22], sids[2]: [11, 22]}) == (2, 2)
    mods, servers = state()
    assert mods == [(1, "after_update", 111), (2, "update_pending", None)]
    assert servers == {sids[0]: None, sids[1]: [1], sids[2]: [1]}

    # +6h: server 1 restarts too and its flag clears; server 2 stays outdated
    check(t0 + 6 * h, {sids[0]: [111, 22], sids[1]: [111, 22], sids[2]: [11, 22]})
    assert state()[1] == {sids[0]: None, sids[1]: None, sids[2]: [1]}

    # +30h: mod 2 never got a new hash, so its update only changed the Workshop page
    check(t0 + 30 * h, {sids[0]: [111, 22], sids[1]: [111, 22], sids[2]: [11, 22]})
    assert state()[0] == [(1, "after_update", 111), (2, "only", 22)]
    rep = mod_versions.report(conn, now=t0 + 30 * h, examples=5)
    assert rep["servers_with_outdated_mods"] == 1 and rep["most_outdated"][0]["mod_id"] == 1
    assert rep["current_versions"]["after_update"]["mods"] == 1


def test_version_checks_spot_per_server_hashes(conn):
    from launcherdb import db, mod_versions
    t0 = dt.datetime(2026, 12, 12, 10, 37, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    with conn.cursor() as cur:
        sids = []
        for i in range(5):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('dayz', %s, 27016, now(), now()) RETURNING id""", (f"10.4.0.{i}",))
            sids.append(cur.fetchone()[0])
        # mod 7: every server its own hash; mod 8: one main hash, one server on another
        for i, sid in enumerate(sids):
            db.record_mods(cur, sid, t0, [(7, "X"), (8, "Y")], "a2s", [700 + i, 80 if i else 81], [])
    conn.commit()
    mod_versions.record(conn, t0, now=t0)
    with conn.cursor() as cur:   # +5h: server 0 shows a new hash for mod 8 with no update behind it
        for i, sid in enumerate(sids):
            db.record_mods(cur, sid, t0 + 5 * h, [(7, "X"), (8, "Y")], "a2s", [700 + i, 82 if i == 0 else 80], [])
    conn.commit()
    mod_versions.record(conn, t0 + 5 * h, now=t0 + 5 * h)
    rep = mod_versions.report(conn, now=t0 + 5 * h, examples=3)
    multi = rep["multi_hash"]
    assert multi["per_server"]["mods"] == 1 and multi["per_server"]["examples"][0]["mod_id"] == 7
    assert multi["one_main"]["mods"] == 1   # mod 8: 4 of 5 servers on hash 80
    assert rep["new_hashes"] == {"after_an_update": 0, "without_an_update": 1}
    assert rep["flagged_over_2_days"] == {"servers": 0, "mods": 0}


def test_same_server_hash_changes_with_and_without_updates(conn):
    from launcherdb import db, mod_versions
    d1 = dt.datetime(2026, 12, 11, 20, 37, tzinfo=dt.timezone.utc)
    d2 = d1 + dt.timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.5.0.1', 27016, now(), now()) RETURNING id""")
        sid = cur.fetchone()[0]
        db.record_mods(cur, sid, d1, [(1, "A"), (2, "B"), (3, "C")], "a2s", [10, 20, 30], [])
        cur.execute("INSERT INTO mods (workshop_id) VALUES (1) ON CONFLICT DO NOTHING")
        cur.execute("INSERT INTO mod_updates (mod_id, updated_at) VALUES (1, %s)", (d1 + dt.timedelta(hours=3),))
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.5.0.2', 27016, now(), now()) RETURNING id""")
        other = cur.fetchone()[0]
        db.record_mods(cur, other, d1, [(3, "C")], "a2s", [31], [])   # hash 31 of mod 3 already known
    conn.commit()
    mod_versions.record(conn, d1, now=d1)
    with conn.cursor() as cur:
        # next day: mod 1 changed after its update, mod 2 changed to a hash nobody had, mod 3
        # caught up to a hash another server already ran, all without updates for 2 and 3
        db.record_mods(cur, sid, d2, [(1, "A"), (2, "B"), (3, "C")], "a2s", [11, 21, 31], [])
    conn.commit()
    mod_versions.record(conn, d2, now=d2)
    same = mod_versions.report(conn, now=d2, examples=3)["same_server"]
    assert same["day"] == "2026-12-12" and same["pairs"] == 3
    assert same["changed_after_update"] == 1 and same["changed_without_update"] == 2
    assert same["without_update_to_known_hash"] == 1 and same["without_update_to_new_hash"] == 1
    assert [e["mod_id"] for e in same["examples"]] == [2]


@pytest.mark.asyncio
async def test_bm_list_keeps_matches_when_a_later_page_fails():
    from launcherdb import battlemetrics

    class FakeBM:
        calls = 0

        async def get(self, url, params=None):
            FakeBM.calls += 1
            if FakeBM.calls == 1:
                return {"data": [{"id": "77", "attributes": {"ip": "1.2.3.4", "portQuery": 27016, "players": 40}}],
                        "links": {"next": "https://api.battlemetrics.com/servers?page%5Bkey%5D=2"}}
            raise RuntimeError(f"BattleMetrics kept failing for {url}")

    found = await battlemetrics.match(FakeBM(), {("1.2.3.4", 27016): (5, 40, 2302)})
    assert list(found) == [5] and found[5]["id"] == "77" and FakeBM.calls == 2


def test_check_totals_survive_absurd_self_reported_counts(conn):
    from launcherdb import totals
    t = dt.datetime(2026, 12, 13, 12, 37, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        for i in range(2):   # two servers each claiming ~2 billion players and a huge queue
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, is_official)
                           VALUES ('dayz', %s, 27016, now(), now(), false) RETURNING id""", (f"10.6.0.{i}",))
            sid = cur.fetchone()[0]
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players,
                           online, queue, rtt_ms, list_verdict)
                           VALUES (%s, %s, 2000000000, 2000000000, 60, true, 2000000000, 40, 'confirmed')""",
                        (sid, t))
    conn.commit()
    assert totals.record(conn, t) == 3
    with conn.cursor() as cur:
        cur.execute("SELECT players, claimed_players, queued FROM check_totals WHERE dim = 'all'")
        assert cur.fetchone() == (2 * totals.PER_SERVER_CAP,) * 3


def test_typical_players_by_two_hour_slot(conn):
    from launcherdb import busy
    now = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.7.0.1', 27016, now(), now()) RETURNING id""")
        sid = cur.fetchone()[0]
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.7.0.2', 27016, now(), now()) RETURNING id""")
        empty = cur.fetchone()[0]
        for day in range(1, 6):          # 5 days: evenings busy (20:37 UTC), mornings quiet (08:37)
            base = now - dt.timedelta(days=day)
            for hour, players in ((8, 5 + day), (20, 50 + day)):
                t = base.replace(hour=hour, minute=37)
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, %s, %s, true), (%s, %s, 0, 0, true)""",
                            (sid, t, players, players, empty, t))
        # one check at 14:37 only: too few for that slot
        cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                       VALUES (%s, %s, 30, 30, true)""", (sid, now - dt.timedelta(hours=-2.6, days=1)))
    conn.commit()
    assert busy.due(conn, now)
    busy.update(conn, now)
    assert not busy.due(conn, now)
    with conn.cursor() as cur:
        cur.execute("SELECT id, typical_players FROM servers WHERE id IN (%s, %s)", (sid, empty))
        got = dict(cur.fetchall())
    typical = got[sid]
    assert len(typical) == 12 and typical[4] == 8 and typical[10] == 53   # medians of 6..10 and 51..55
    assert typical[7] is None and typical[0] is None                      # one check / none
    assert got[empty] is None                                             # never had players
    assert busy.busiest_hour_utc(typical) == 20


@pytest.mark.asyncio
async def test_discord_invites_lookup(conn, monkeypatch):
    import httpx
    from launcherdb import discord_invites
    monkeypatch.setattr(discord_invites, "DELAY", 0)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(discord_invites.asyncio, "sleep", no_sleep)
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.host == "dsc.gg":
            return httpx.Response(302, headers={"location": "https://discord.com/invite/Real99"})
        code = req.url.path.rsplit("/", 1)[-1]
        if code == "Busy1" and sum("Busy1" in c for c in calls) == 1:
            return httpx.Response(429, json={"retry_after": 2})
        if code in ("Busy1", "Real99"):
            return httpx.Response(200, json={"guild": {"id": "1", "name": f"Guild {code}"},
                                             "approximate_member_count": 1200, "approximate_presence_count": 300})
        return httpx.Response(404, json={"code": 10006})

    now = dt.datetime(2026, 12, 14, 14, 0, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        for ip, link in (("10.8.0.1", "discord.gg/Busy1"), ("10.8.0.2", "discord.gg/Gone"),
                         ("10.8.0.3", "dsc.gg/short"), ("10.8.0.4", "discord.gg/Busy1")):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, discord)
                           VALUES ('dayz', %s, 27016, now(), now(), %s)""", (ip, link))
    conn.commit()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await discord_invites.backfill(conn, client, now)
    assert r == {"due": 3, "ok": 2, "invalid": 1, "unresolved": 0, "errors": 0, "stopped": None}
    with conn.cursor() as cur:
        cur.execute("SELECT link, code, guild_name, members, online, status FROM discord_invites ORDER BY link")
        rows = cur.fetchall()
    assert rows == [("discord.gg/Busy1", "Busy1", "Guild Busy1", 1200, 300, "ok"),
                    ("discord.gg/Gone", "Gone", None, None, None, "invalid"),
                    ("dsc.gg/short", "Real99", "Guild Real99", 1200, 300, "ok")]
    with conn.cursor() as cur:
        cur.execute("SELECT guild_id, date::text, members, online FROM discord_history")
        assert cur.fetchall() == [("1", "2026-12-14", 1200, 300)]                    # two links, one community
    discord_invites._save(conn, "discord.gg/Busy1", now + dt.timedelta(days=3), "ok", "Busy1",
                          {"guild": {"id": "1", "name": "G"}, "approximate_member_count": 1250})
    discord_invites._save(conn, "discord.gg/Busy1", now + dt.timedelta(days=6), "invalid", "Busy1")   # adds nothing
    assert discord_invites.history_summary(conn) == {
        "communities": 1, "readings": 2, "with_history": 1, "grew": 1, "shrank": 0,
        "from": "2026-12-14", "to": "2026-12-17"}
    with conn.cursor() as cur:                                                       # back to one reading
        cur.execute("DELETE FROM discord_history")
        cur.execute("UPDATE discord_invites SET status = 'ok', checked_at = %s WHERE code = 'Busy1'", (now,))
    conn.commit()
    from launcherdb import db
    db.init_schema(conn)                                                             # start-up keeps what we had
    assert discord_invites.history_summary(conn)["readings"] == 1
    assert discord_invites._due(conn, now) == []                                    # all fresh
    assert len(discord_invites._due(conn, now + dt.timedelta(days=4))) == 2          # ok ones refresh
    assert discord_invites.code_of("Discord.com/invite/AbC-1") == "AbC-1"
    assert discord_invites.code_of("dsc.gg/x") is None


def test_discord_link_sources(conn):
    """A link in the description survives checks that don't read it; one in the map name counts."""
    from launcherdb import a2s, db, names, steam
    from launcherdb.scan import Result, _write_results
    now = dt.datetime(2026, 12, 14, 14, 0, tzinfo=dt.timezone.utc)

    def link(settings, found, name="Plain name", minutes=0):
        ni = names.NameInfo(discord=found)
        with conn.cursor() as cur:
            sid = db.upsert_server(cur, "dayz", "10.9.0.1", 27016, None, None, name, "m", "1",
                                   now + dt.timedelta(minutes=minutes), True, name_info=ni, settings=settings)
            cur.execute("SELECT discord FROM servers WHERE id = %s", (sid,))
            return cur.fetchone()[0]
    assert link({"d": "x"}, "discord.gg/abc") == "discord.gg/abc"      # daily scan, from the description
    assert link(None, None) == "discord.gg/abc"                        # regular check: not read, so kept
    assert link(None, "discord.gg/new") == "discord.gg/new"            # a link in the name wins
    assert link({"d": "y"}, None) is None                              # read again and gone
    conn.commit()
    listed = steam.ListedServer("10.9.0.2", 27016, 2302, "1", "Atlas", "discord.gg/AtlasRust", "1", 5, 60, "")
    info = a2s.ServerInfo("Atlas", "discord.gg/AtlasRust", "d", "D", 0, 5, 60, 0, "d", "l", False, True, "1", game_port=2302)
    _write_results(conn, [Result(listed, info=info)], now, with_mods=False)
    with conn.cursor() as cur:
        cur.execute("SELECT discord FROM servers WHERE ip = '10.9.0.2'")
        assert cur.fetchone()[0] == "discord.gg/AtlasRust"


def test_mod_report_networks_and_brands():
    from launcherdb import mod_report as mr
    assert mr.brand_of("Rearmed EU4 | Solo Duo Trio") == "rearmed"
    assert mr.brand_of("[EU] DayZ Vanilla 1PP x10 loot") is None
    common = [1, 2]
    servers = [   # (id, ip, name, discord, mod_ids, avg)
        (1, "1.1.1.1", "Rearmed EU1", None, common + [100, 101, 102], 50.0),
        (2, "2.2.2.2", "Rearmed EU2", None, common + [100, 101, 102], 5.0),      # brand + same mods
        (3, "3.3.3.3", "Rearmed US", None, common + [200, 201], 0.0),           # brand, other mods
        (4, "4.4.4.4", "Other land", "discord.gg/abc", common + [300], 0.0),
        (5, "5.5.5.5", "Totally else", "https://discord.com/invite/ABC", common, 0.0),  # same Discord
        (6, "6.6.6.6", "Lonely", None, common + [400], 0.0),
        (7, "6.6.6.6", "Neighbour", None, common + [400], 0.0),                 # same IP + same mods
    ] + [(10 + i, f"9.9.9.{i}", f"Filler{i}", None, common, 0.0) for i in range(10)]
    joins = []
    net = mr.networks(servers, joins)
    assert net[1] == net[2] != net[3]
    assert sorted(h for *_, h in joins) == ["brand", "discord", "same IP"]
    assert net[4] == net[5] and net[6] == net[7] and net[6] != net[1]


def test_mod_report(conn):
    from launcherdb.db import _store_list
    from launcherdb import mod_report
    now = dt.datetime(2026, 12, 14, 18, 0, tzinfo=dt.timezone.utc)
    day = dt.timedelta(days=1)
    with conn.cursor() as cur:
        mods = [  # id, title, subs, lifetime, created, updated, status, tags
            (1, "CF", 900_000, 1_000_000, now - 2000 * day, now - 10 * day, "public", ["Mod"]),
            (2, "Kept", 8_000, 10_000, now - 400 * day, now - 20 * day, "public", ["Weapons"]),
            (3, "Faded", 500, 20_000, now - 1500 * day, now - 900 * day, "public", ["Weapons"]),
            (4, "Gone", None, None, None, None, "removed", None),
            (5, "Busy mod", 3_000, 5_000, now - 300 * day, now - 5 * day, "public", ["Map"]),
        ]
        for m in mods:
            cur.execute("""INSERT INTO mods (workshop_id, title, subscribers, lifetime_subscribers, created_at,
                           updated_at, status, tags) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", m)
        cur.execute("INSERT INTO mod_dependencies VALUES (2, 1), (3, 1), (5, 1)")
        for i in range(12):
            cur.execute("INSERT INTO mod_updates (mod_id, updated_at) VALUES (2, %s)", (now - (30 * i + 20) * day,))
        for d, subs in ((now.date() - 3 * day, 7_000), (now.date() - day, 8_000)):
            cur.execute("INSERT INTO mod_daily (mod_id, date, subscribers) VALUES (2, %s, %s)", (d, subs))
        ids = []
        for i in range(40):   # 40 single-server networks: first 10 run mod 5 and are busy
            mods_on = [1, 2, 5] if i < 10 else [1, 2, 3] if i < 30 else [1, 4]
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name, mod_ids,
                                                mods_outdated)
                           VALUES ('dayz', %s, 2302, now(), %s, %s, %s, %s) RETURNING id""",
                        (f"10.9.{i}.1", now, f"Server{i:02d}xyz", mods_on, [2] if i == 35 else None))
            sid = cur.fetchone()[0]
            ids.append(sid)
            players = 30 if i < 10 else 1
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                           VALUES (%s, %s, %s, %s, true)""", (sid, now - dt.timedelta(hours=3), players, players))
            first = [1, 2] if i < 10 else mods_on           # the busy ten added mod 5 this week
            for d, lst in ((now.date() - 5 * day, first), (now.date() - day, mods_on)):
                _store_list(cur, sid, d, lst, None, "a2s")
        for i in range(5):   # half the busy servers are in Russia
            cur.execute("INSERT INTO ip_info (ip, country) VALUES (%s, 'RU')", (f"10.9.{i}.1",))
    conn.commit()
    mod_report.MIN_NETWORKS, saved = 5, mod_report.MIN_NETWORKS
    try:
        assert mod_report.due(conn, now)
        rep = mod_report.run_and_log(conn, now)
    finally:
        mod_report.MIN_NETWORKS = saved
    assert not mod_report.due(conn, now) and mod_report.latest(conn)["generated_at"] == now.isoformat()
    w = rep["workshop"]
    assert w["mods_counted"] == 4 and [r["title"] for r in w["best_kept"]][:2] == ["CF", "Kept"]
    assert w["worst_kept"][0]["title"] == "Faded" and w["abandoned_but_used"][0]["title"] == "Faded"
    assert w["removed_but_used"]["top"][0] == {"mod_id": 4, "title": "Gone", "status": "removed", "networks": 10}
    assert w["rising"]["top"][0]["gained"] == 1000 and w["outdated_on_servers"][0]["title"] == "Kept"
    assert {r["group"] for r in w["by_framework"]} == {"CF", "no dependencies"}
    s = rep["on_servers"]
    assert s["networks"] == 40 and s["busy_networks"] == 10 and s["busy_share"] == 0.25
    assert {r["region"]: r["busy_share"] for r in s["by_region"]} == {"eu": round(5 / 35, 3), "ru": 1.0}
    rows = {r["title"]: r for r in s["most_used"]}
    busy_mod = rows["Busy mod"]   # 5 RU networks (expect 5 busy) + 5 EU (expect 5/35 each)
    assert busy_mod["lift"] == 4.0 and busy_mod["expected_busy"] == round(5 + 5 * 5 / 35, 1)
    assert busy_mod["lift_region_adjusted"] == round(10 / (5 + 25 / 35), 2) and busy_mod["regions"] == {"ru": 5, "eu": 5}
    assert rows["Faded"]["lift_region_adjusted"] == 0.0 and rows["CF"]["lift_region_adjusted"] == 1.0
    assert "Faded" not in [r["title"] for r in s["lowest_lift"]]   # 20 EU networks: 2.9 busy expected, too few
    assert all(r["expected_busy"] >= 3 for r in s["lowest_lift"])
    assert all(r["busy_networks"] >= 3 for r in s["highest_lift"])
    assert "on_servers" not in w["by_last_update"][0]
    big = s["biggest_networks"][0]
    assert big["servers"] == 1 and big["examples"] and big["joined_by"] == {}
    import json as _json
    short = mod_report.summary(rep)
    assert len(_json.dumps(short)) < 4000 and short["networks"]["networks"] == 40
    moves = s["adds_and_drops"]
    assert moves["gaining"][0] == {"mod_id": 5, "title": "Busy mod", "added": 10, "dropped": 0}


def test_empty_ip_farms(conn):
    from launcherdb import ip_farms
    now = dt.datetime(2026, 12, 15, 2, 0, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        ids = {}
        for ip, n in (("10.20.0.1", 12), ("10.20.0.2", 12), ("10.20.0.3", 5)):
            for k in range(n):
                cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                               VALUES ('dayz', %s, %s, now(), %s, %s) RETURNING id""",
                            (ip, 2302 + k * 10, now - dt.timedelta(hours=1), f"Fakename{k} |X15LOOT|TRADER"))
                ids.setdefault(ip, []).append(cur.fetchone()[0])
                for h in (100, 50, 2):    # four days of history, all empty
                    cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                                   VALUES (%s, %s, 0, 0, true)""", (ids[ip][-1], now - dt.timedelta(hours=h)))
        cur.execute("UPDATE player_checks SET a2s_players = 4, steam_players = 4 WHERE server_id = %s",
                    (ids["10.20.0.2"][3],))                       # one real server on the second IP
        cur.execute("UPDATE servers SET override = 'genuine' WHERE id = %s", (ids["10.20.0.1"][0],))
    conn.commit()

    r = ip_farms.evaluate(conn, now)
    assert r["ips_flagged"] == 1 and r["servers_on_them"] == 12 and r["excluded_now"] == 11
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), count(*) FILTER (WHERE excluded = 'empty_ip_farm') FROM servers "
                    "WHERE host(ip) LIKE '10.20.0.%%' GROUP BY 1 ORDER BY 1")
        assert cur.fetchall() == [("10.20.0.1", 11), ("10.20.0.2", 0), ("10.20.0.3", 0)]
        # a player turns up on the farm IP: it comes back
        cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                       VALUES (%s, %s, 2, 2, true)""", (ids["10.20.0.1"][5], now - dt.timedelta(minutes=30)))
    conn.commit()
    r = ip_farms.evaluate(conn, now)
    assert r["ips_flagged"] == 0 and r["restored_now"] == 11 and r["servers_hidden"] == 0

    # too little history: nothing flagged
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks WHERE checked_at < %s", (now - dt.timedelta(hours=60),))
    conn.commit()
    assert ip_farms.evaluate(conn, now)["enough_history"] is False


def test_status_last_24h(conn):
    from launcherdb import status
    now = dt.datetime(2026, 12, 15, 15, 0, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM scan_runs")
        for i, (kind, start, fin, listed, answered, err) in enumerate([
                ("light", now - 30 * h, now - 30 * h, 100, 90, None),          # older than a day: left out
                ("light", now - 20 * h, now - 20 * h, 4000, 3900, None),
                ("light", now - 18 * h, now - 18 * h, 4100, 4000, None),
                ("light", now - 12 * h, None, None, None, "RuntimeError: no SCUM master proxy answered"),
                ("light", now - 10 * h, None, None, None, None),                # never finished
                ("full", now - 8 * h, now - 8 * h, 4200, 4100, None),
                ("imports", now - 6 * h, now - 6 * h, None, 25, None),
                ("light", now - 0.5 * h, None, None, None, None)]):           # still running
            cur.execute("""INSERT INTO scan_runs (kind, started_at, finished_at, servers_listed, servers_answered, error)
                           VALUES (%s, %s, %s, %s, %s, %s)""", (kind, start, fin, listed, answered, err))
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, excluded)
                       VALUES ('dayz', '10.30.0.1', 2302, now(), %s, 'empty_ip_farm')""", (now - h,))
        d = status.last_24h(cur, now)
    assert d["light"] == {"ok": 2, "failed": 1, "unfinished": 1, "listed": [4000, 4100], "answered": [3900, 4000],
                          "longest_gap_h": 9.5, "last_started": (now - 0.5 * h).isoformat(timespec="minutes")}
    assert d["full"] == {"ok": 1, "failed": 0, "unfinished": 0, "listed": [4200, 4200], "answered": [4100, 4100]}
    assert d["imports"] == {"ok": 1, "failed": 0, "unfinished": 0, "answered": [25, 25]}
    assert [f["kind"] for f in d["failures"]] == ["light"] and d["failures"][0]["error"].startswith("RuntimeError")
    assert d["hidden"] == {"empty_ip_farm": 1}


def test_record_mods_drops_impossible_workshop_ids(conn):
    from launcherdb import db
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.40.0.1', 2302, now(), now()) RETURNING id""")
        sid = cur.fetchone()[0]
        db.record_mods(cur, sid, dt.date(2026, 12, 15),
                       [(1559212036, "CF"), (2**64 - 1, "junk"), (-5, "junk2"), (1564026768, "COT")],
                       "a2s", hashes=[11, 22, 33, 44])
        cur.execute("SELECT mod_ids, mod_hashes FROM servers WHERE id = %s", (sid,))
        assert cur.fetchone() == ([1559212036, 1564026768], [11, 44])
        cur.execute("SELECT mod_id, hash FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists)) WHERE server_id = %s ORDER BY load_order", (sid,))
        assert cur.fetchall() == [(1559212036, 11), (1564026768, 44)]


def test_keys_are_redacted_from_logs_and_run_errors(conn, monkeypatch):
    import logging
    from launcherdb import db, redact
    monkeypatch.setenv("STEAM_API_KEY", "ABCDEF0123456789SECRETKEY")
    msg = ("HTTPStatusError: Server error '502 Bad Gateway' for url "
           "'https://api.steampowered.com/IGameServersService/GetServerList/v1/?key=ABCDEF0123456789SECRETKEY&limit=10'")
    out = redact.redact(msg)
    assert "SECRETKEY" not in out and "key=***&limit=10" in out
    assert redact.redact("GET https://x/y?token=abc123def&x=1") == "GET https://x/y?token=***&x=1"
    assert redact.redact("Authorization: Bearer eyJhbGciOi.abc-def_ghi") == "Authorization: Bearer ***"
    assert redact.redact("raw ABCDEF0123456789SECRETKEY in text") == "raw *** in text"
    assert redact.redact(None) is None and redact.redact("monkey business") == "monkey business"

    try:
        raise RuntimeError(msg)
    except RuntimeError:
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "Light check failed", None, sys.exc_info())
    text = redact.RedactingFormatter("%(message)s").format(rec)
    assert "Light check failed" in text and "Traceback" in text and "SECRETKEY" not in text

    run = db.start_run(conn, "light")
    db.finish_run(conn, run, error=msg)
    with conn.cursor() as cur:
        cur.execute("SELECT error FROM scan_runs WHERE id = %s", (run,))
        assert "SECRETKEY" not in cur.fetchone()[0]
        # errors stored before the fix are cleaned when the schema is applied
        cur.execute("INSERT INTO scan_runs (kind, error) VALUES ('light', %s) RETURNING id",
                    ("HTTPStatusError: for url 'https://s/?key=OLDKEY999&x=1'",))
        old = cur.fetchone()[0]
    conn.commit()
    db.init_schema(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT error FROM scan_runs WHERE id = %s", (old,))
        assert cur.fetchone()[0] == "HTTPStatusError: for url 'https://s/?key=***&x=1'"


def test_suspect_counts(conn):
    from launcherdb import suspect_counts
    now = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        def server(ip, name, port=2302):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                           VALUES ('dayz', %s, %s, now(), now(), %s) RETURNING id""", (ip, port, name))
            return cur.fetchone()[0]
        boosted = [server("10.50.0.1", f"RU boosted {i}", 2302 + 10 * i) for i in range(2)]   # same host
        real = server("10.50.0.2", "Honest busy")
        queue_only = server("10.50.0.3", "Queue odd")
        quiet = server("10.50.0.4", "Quiet")
        for h in range(0, 48, 4):                     # 12 checks over two days
            t = now - dt.timedelta(hours=h + 1)
            for sid in boosted:                        # claims 80, Steam 0, queue = players
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online,
                                                          queue, list_verdict) VALUES (%s, %s, 0, 80, true, 80, 'confirmed')""",
                            (sid, t))
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online, queue)
                           VALUES (%s, %s, 60, 62, true, 0)""", (real, t))
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online, queue)
                           VALUES (%s, %s, 30, 30, true, 30)""", (queue_only, t))
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                           VALUES (%s, %s, 0, 2, true)""", (quiet, t))
        rep = suspect_counts.report(cur, now)
        small = suspect_counts.compact(cur, now)
    names = {r["name"]: r for r in rep["servers_list"]}
    assert set(names) == {"RU boosted 0", "RU boosted 1", "Queue odd"}
    b = names["RU boosted 0"]
    assert b["own_over_steam"] and b["queue_equals_players"] and b["steam_zero_share"] == 1.0 and b["checks"] == 12
    assert names["Queue odd"]["queue_equals_players"] and not names["Queue odd"]["own_over_steam"]
    assert rep["servers"] == 3 and rep["both"] == 2 and rep["players_claimed_avg"] == 190
    assert rep["by_ip"][0] == {"ip": "10.50.0.1", "network": None, "country": None, "servers": 2,
                               "own_avg_total": 160.0, "both_signs": 2, "example": "RU boosted 0"}
    assert small["top_ips"][0] == ["10.50.0.1", 2, 160.0, 2] and small["servers"] == 3


def test_inflated_counts_use_steams_figure(conn):
    from launcherdb import a2s, playerlist, steam, suspect_counts
    from launcherdb.scan import Result, _write_results
    now = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        ids = []
        for i in range(2):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                           VALUES ('dayz', '10.60.0.1', %s, now(), now(), %s) RETURNING id""",
                        (27016 + 10 * i, f"Boosted {i}"))
            ids.append(cur.fetchone()[0])
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                       VALUES ('dayz', '10.60.0.2', 27016, now(), now(), 'Only high') RETURNING id""")
        high_only = cur.fetchone()[0]                  # own count far above Steam's, but no queue sign
        for h in range(2, 50, 4):
            t = now - dt.timedelta(hours=h)
            for sid in ids:
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online,
                                                          queue, list_verdict) VALUES (%s, %s, 0, 80, true, 80, 'confirmed')""",
                            (sid, t))
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online,
                                                      queue, list_verdict) VALUES (%s, %s, 0, 40, true, 0, 'confirmed')""",
                        (high_only, t))
    conn.commit()

    r = suspect_counts.apply(conn, now)
    assert r == {"counted_at_steam": 2, "newly_marked": 2, "unmarked": 0, "checks_recounted": 24}
    with conn.cursor() as cur:
        assert suspect_counts.flagged(cur) == set(ids)
        cur.execute("SELECT count(*) FROM player_checks WHERE list_verdict = 'confirmed'")
        assert cur.fetchone()[0] == 12                 # only the server with one sign keeps its verdicts
    assert suspect_counts.apply(conn, now)["newly_marked"] == 0     # nothing changes on a second run

    # a new check of a marked server is stored as 'inflated' and counted at Steam's figure
    listed = steam.ListedServer("10.60.0.1", 27016, 2302, None, "Boosted 0", "chernarusplus", "1.29", 0, 100,
                                "battleye,lqs80")
    info = a2s.ServerInfo("Boosted 0", "chernarusplus", "dayz", "DayZ", 0, 80, 100, 0, "d", "l",
                          False, True, "1.29", game_port=2302, keywords="battleye,lqs80")
    plist = playerlist.ListSummary(count=80, named=0, zero_time=0, same_time=2)    # DayZ sends blank names
    res = Result(listed, info, plist=plist)
    assert res.list_verdict == "confirmed"           # the list alone would vouch for 80
    _write_results(conn, [res], now, with_mods=False)
    assert res.inflated and res.list_verdict == "inflated"
    with conn.cursor() as cur:
        cur.execute("SELECT list_verdict FROM player_checks WHERE server_id = %s AND checked_at = %s", (ids[0], now))
        assert cur.fetchone()[0] == "inflated"
    assert playerlist.honest_count(80, 0, "inflated") == 0

    # the signs go away: unmarked
    with conn.cursor() as cur:
        cur.execute("UPDATE player_checks SET queue = 0 WHERE server_id = ANY(%s)", (ids,))
    conn.commit()
    assert suspect_counts.apply(conn, now)["unmarked"] == 2
    with conn.cursor() as cur:
        assert suspect_counts.flagged(cur) == set()


def test_pz_round_trip(conn, monkeypatch):
    from launcherdb import a2s, config, current, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "GAME", "pz")
    monkeypatch.setattr(config, "IS_DAYZ", False)
    monkeypatch.setattr(config, "IS_PZ", True)
    monkeypatch.setattr(config, "WANTS_SETTINGS", True)
    now = dt.datetime(2026, 12, 18, 16, 0, tzinfo=dt.timezone.utc)
    ls = steam.ListedServer("10.70.0.1", 16261, 16261, None, "Knox Survivors | discord.gg/knox", "muldraugh, ky",
                            "42.23.0", 14, 32, ";modded;pvp;VERSION:42.23.0")
    info = a2s.ServerInfo("Knox Survivors | discord.gg/knox", "Muldraugh, KY", "zomboid", "Project Zomboid", 108600,
                          14, 32, 0, "d", "l", False, True, "42.23.0", game_port=16261,
                          keywords=";modded;pvp;VERSION:42.23.0")
    res = Result(ls, info, settings={"modCount": "2", "mods": "TchernoLib;ElyonLib", "lastWipe": "1796781212",
                                     "open": "1", "public": "1"})
    _write_results(conn, [res], now, with_mods=False)
    # a light check later: keywords only, no rules
    _write_results(conn, [Result(ls, info)], now + dt.timedelta(hours=2), with_mods=False)
    with conn.cursor() as cur:
        cur.execute("SELECT tags, settings->>'mods', wiped_at, version, map, is_official FROM servers")
        tags, mods, wiped, version, map_, official = cur.fetchone()
    assert tags == ["build:42.23.0", "b42", "pvp", "modded"] and mods == "TchernoLib;ElyonLib"
    assert wiped == dt.datetime.fromtimestamp(1796781212, dt.timezone.utc) and version == "42.23.0"
    assert map_ == "muldraugh, ky" and official is False
    assert current.refresh(conn) == 1


def test_list_guard(conn):
    import pytest
    from launcherdb import list_guard, steam
    assert steam._capped(9998) and steam._capped(9800) and not steam._capped(9700)
    now = dt.datetime.now(dt.timezone.utc)
    h = dt.timedelta(hours=1)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM scan_runs")
        for i, n in enumerate([13500, 13600, 13400, 13700]):
            cur.execute("""INSERT INTO scan_runs (kind, started_at, finished_at, servers_listed)
                           VALUES ('light', %s, %s, %s)""", (now - (10 - 2 * i) * h, now - (10 - 2 * i) * h, n))
    conn.commit()
    list_guard.check(conn, "light", 12000)           # normal wobble: fine
    list_guard.check(conn, "full", 3000)             # no full-scan history: not judged
    with pytest.raises(list_guard.IncompleteList) as e:
        list_guard.check(conn, "light", 5301)        # the 18 Dec case
    assert str(e.value).startswith(list_guard.ERROR_PREFIX) and "13550" in str(e.value)
    with conn.cursor() as cur:                       # three refused in a row: accept the drop
        for i in range(3):
            cur.execute("""INSERT INTO scan_runs (kind, started_at, finished_at, error)
                           VALUES ('light', %s, %s, %s)""", (now - (1.5 - 0.5 * i) * h, now - (1.5 - 0.5 * i) * h,
                                                            str(e.value)))
    conn.commit()
    with pytest.raises(list_guard.IncompleteList):   # three in 90 minutes: too soon (30-minute checks)
        list_guard.check(conn, "light", 5301)
    with conn.cursor() as cur:
        cur.execute("UPDATE scan_runs SET started_at = started_at - interval '4 hours'")
    conn.commit()
    list_guard.check(conn, "light", 5301)


@pytest.mark.parametrize("game, regular", [
    ("scum", ("22 1-23/2 * * *", "52 8 * * *")), ("asa", ("52 */2 * * *", "")), ("pz", ("52 1-23/2 * * *", "")),
    ("dayz", ("37 */2 * * *", "7 4 * * *")), ("rust", ("7 1-23/2 * * *", ""))])
def test_every_30_minutes(monkeypatch, game, regular):
    from launcherdb import config, main
    crons = main.triggers(";".join(regular)) + main.triggers(config._EXTRA_CHECKS.get(game, "")
                                                             or config._QUICK_CHECKS[game])
    day = dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)
    times = []
    for c in crons:
        t = c.get_next_fire_time(None, day)
        while t < day + dt.timedelta(days=1):
            times.append(t)
            t = c.get_next_fire_time(t, t + dt.timedelta(seconds=1))
    times.sort()     # no two at the same minute, none missing
    assert len(times) == 48 and {b - a for a, b in zip(times, times[1:])} == {dt.timedelta(minutes=30)}


def test_quick_count():
    from launcherdb.quick import count
    assert count(50, 20, 21, "confirmed", None) == 50        # filled up since: its list backs it
    assert count(95, 0, 95, "inflated", "inflated") == 0     # known to inflate: Steam's figure
    assert count(120, 3, 120, "fake", "fake") == 3
    assert count(20, 50, 50, None, None) == 20               # emptied since
    assert count(700, 640, 650, None, None) == 700           # list too long to judge, honest before
    assert count(700, 10, 650, None, "fake") == 10


@pytest.mark.asyncio
async def test_quick_check(conn, monkeypatch):
    from launcherdb import a2s, config, current, quick
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    then = now - dt.timedelta(minutes=30)
    rows = {   # name: (last own, last Steam, trust, hours since players)
        "Filling": (10, 10, 90, 1), "Silent": (30, 30, 90, 1), "Idle": (0, 0, 90, 90), "Shady": (9, 9, 20, 1)}
    ids = {}
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        cur.execute("DELETE FROM server_current")
        for n, (name, (own, st, trust, ago)) in enumerate(rows.items()):
            cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name,
                               trust_score, last_populated) VALUES ('dayz', %s, 1, 2, now(), now(), %s, %s, %s)
                           RETURNING id""", (f"10.88.0.{n + 1}", name, trust, now - dt.timedelta(hours=ago)))
            ids[name] = cur.fetchone()[0]
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players,
                               online) VALUES (%s, %s, %s, %s, 60, true)""", (ids[name], then, st, own))
    conn.commit()
    current.refresh(conn, then)
    asked = []

    async def info(ip, port, timeout=2.5):
        asked.append(ip)
        if ip == "10.88.0.2":
            raise TimeoutError
        return a2s.ServerInfo("Filling", "enoch", "dayz", "DayZ", 0, 45, 60, 0, "d", "l", False, True, "1",
                              keywords="battleye,lqs7")

    async def players(ip, port, timeout=2.5):
        return [a2s.Player("", 0, 60.0 + 61 * i) for i in range(45)]
    monkeypatch.setattr(a2s, "query_info", info)
    monkeypatch.setattr(a2s, "query_players", players)
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    r = await quick.check(conn, now)
    assert (r["asked"], r["answered"], r["players"]) == (2, 1, 45) and set(asked) == {"10.88.0.1", "10.88.0.2"}
    with conn.cursor() as cur:
        cur.execute("SELECT server_id, players, queue, checked_at FROM server_current ORDER BY server_id")
        got = {x[0]: x[1:] for x in cur.fetchall()}
        assert got[ids["Filling"]] == (45, 7, then)                   # regular check time stays
        assert got[ids["Silent"]][0] == 30                            # no reply: left as it was
        cur.execute("SELECT server_id, players FROM quick_checks")
        assert cur.fetchall() == [(ids["Filling"], 45)]
        cur.execute("SELECT count(*) FROM player_checks WHERE checked_at = %s", (now,))
        assert cur.fetchone()[0] == 0
    conn.commit()
    # a busy check asks only servers showing players; one that has emptied then drops out
    with conn.cursor() as cur:
        cur.execute("UPDATE server_current SET players = 0 WHERE server_id = %s", (ids["Silent"],))
    conn.commit()
    asked.clear()
    r = await quick.check(conn, now + dt.timedelta(minutes=10), busy=True)
    assert (r["kind"], r["asked"]) == ("busy", 1) and set(asked) == {"10.88.0.1"}
    asked.clear()
    assert (await quick.check(conn, now + dt.timedelta(minutes=20)))["asked"] == 2
    await quick.check(conn, now + dt.timedelta(days=15))              # old rows go
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM quick_checks WHERE checked_at = %s", (now,))
        assert cur.fetchone()[0] == 0


def test_list_health(conn):
    from launcherdb import status
    now = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM scan_runs")
        for start, listed, farm, err in [(now - 4 * h, 13500, 4700, None),
                                         (now - 2.4 * h, None, None, "list incomplete: 5301 servers listed, usually 13500"),
                                         (now - 0.4 * h, 13629, 175813, None)]:
            cur.execute("""INSERT INTO scan_runs (kind, started_at, finished_at, servers_listed, farm_listings, error)
                           VALUES ('light', %s, %s, %s, %s, %s)""", (start, start, listed, farm, err))
        d = status.list_health(cur, now)
    assert d["refused"] == 1 and d["servers_listed"] == [13500, 13629] and d["farm_listings"] == [4700, 175813]
    assert d["recent"][1] == ["16:36", "l", None, None, "refused"]


def test_asa_round_trip(conn, monkeypatch):
    from launcherdb import asa, config, current, steam
    from launcherdb.scan import Result, _query_server, _write_results
    for k, v in {"GAME": "asa", "IS_DAYZ": False, "IS_ASA": True, "LIST_ONLY": True, "WANTS_SETTINGS": True}.items():
        monkeypatch.setattr(config, k, v)
    now = dt.datetime(2026, 12, 19, 14, 0, tzinfo=dt.timezone.utc)
    raw = {"Name": "EU-PVE-Dragontopia6600", "IP": "10.71.0.1", "Port": 7790, "NumPlayers": 70, "MaxPlayers": 70,
           "MapName": "Dragontopia_WP", "SessionIsPve": 1, "HasPassword": 0, "Battleye": 1,
           "PlatformType": "PC+PS5+XSX", "BuildId": 103, "MinorBuildId": 5, "ClusterId": "",
           "DayTime": "12", "ModIDs": ""}
    e = asa.entry_of(raw, official_list=True)
    asa._last.clear()
    asa._last[(e.ip, e.port)] = e
    ls = steam.ListedServer(e.ip, e.port, e.port, None, e.name, e.map, e.version, e.players, e.max_players, "",
                            password=False)
    res = Result(ls)
    asyncio.run(_query_server(res, want_rules=True, players="all"))
    assert res.info.players == 70 and res.settings["official"] == "1"
    _write_results(conn, [res], now, with_mods=False)
    with conn.cursor() as cur:
        cur.execute("SELECT tags, is_official, map_name, version, settings->>'platforms' FROM servers")
        tags, official, map_name, version, plat = cur.fetchone()
    assert tags == ["official", "pve", "crossplay", "vanilla", "battleye"] and official is True
    assert map_name == "Dragontopia" and version == "103.5" and plat == "PC+PS5+XSX"
    assert current.refresh(conn) == 1


def test_pz_and_asa_mod_lists():
    from launcherdb import asa, db, pz
    assert asa.mod_list(None) is None and asa.mod_list({"official": "1"}) == []
    assert asa.mod_list({"mod_ids": "947033,935408,x"}) == [(947033, ""), (935408, "")]
    assert pz.mod_list(None) is None and pz.mod_list({"modCount": "3"}) is None   # list missing
    assert pz.mod_list({"modCount": "0"}) == []
    ml = pz.mod_list({"mods": "Brita; ArmorMod;brita", "modCount": "3"})
    assert [n for _, n in ml] == ["Brita", "ArmorMod"] and ml[0][0] == pz.mod_key("brita")
    assert all(0 < k <= db.MAX_WORKSHOP_ID for k, _ in ml) and pz.mod_key("Brita") != pz.mod_key("ArmorMod")
    b42 = pz.mod_list({"mods": "\\damnlib;damnlib;\\tsarslib", "modCount": "3"})   # B42 writes '\\id'
    assert b42 == [(pz.mod_key("damnlib"), "damnlib"), (pz.mod_key("tsarslib"), "tsarslib")]


def test_asa_mod_history_and_usage(conn, monkeypatch):
    from launcherdb import asa, config, mod_usage, steam
    from launcherdb.scan import Result, _query_server, _write_results
    for k, v in {"GAME": "asa", "IS_DAYZ": False, "IS_ASA": True, "LIST_ONLY": True, "WANTS_SETTINGS": True}.items():
        monkeypatch.setattr(config, k, v)
    asa._last.clear()

    def check(day: int, mods_by_server: dict[str, str], players=20):
        now = dt.datetime(2026, 12, day, 14, 0, tzinfo=dt.timezone.utc)
        results = []
        for ip, mods in mods_by_server.items():
            e = asa.entry_of({"Name": f"Srv {ip}", "IP": ip, "Port": 7777, "NumPlayers": players, "MaxPlayers": 70,
                              "MapName": "Ragnarok_WP", "SessionIsPve": 1, "HasPassword": 0, "PlatformType": "PC",
                              "BuildId": 103, "MinorBuildId": 5, "ModIDs": mods}, official_list=False)
            asa._last[(e.ip, e.port)] = e
            r = Result(steam.ListedServer(e.ip, 7777, 7777, None, e.name, e.map, e.version, players, 70, "",
                                          password=False))
            asyncio.run(_query_server(r, want_rules=True, players="all"))
            results.append(r)
        _write_results(conn, results, now, with_mods=False)   # also records the player checks

    check(10, {"10.9.0.1": "111,222", "10.9.0.2": "111", "10.9.0.3": ""})
    check(17, {"10.9.0.1": "111,333", "10.9.0.2": "111", "10.9.0.3": "222"})
    with conn.cursor() as cur:
        cur.execute("""SELECT host(s.ip), array_agg(sm.mod_id ORDER BY sm.load_order) FROM server_mods_on('2026-12-17') sm
                       JOIN servers s ON s.id = sm.server_id GROUP BY 1 ORDER BY 1""")
        assert cur.fetchall() == [("10.9.0.1", [111, 333]), ("10.9.0.2", [111]), ("10.9.0.3", [222])]
        cur.execute("SELECT mod_ids, mods_source FROM servers WHERE ip = '10.9.0.1'")
        assert cur.fetchone() == ([111, 333], "list")
    rep = mod_usage.report(conn, dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.timezone.utc))
    assert rep["busy_servers"] == 3, rep
    assert rep["mods_in_use_today"] == 3 and rep["servers_with_mods_today"] == 3 and rep["busy_servers"] == 3
    assert rep["top_by_servers"][0]["id"] == 111 and rep["top_by_servers"][0]["servers"] == 2
    moves = {m["id"]: m["change"] for m in rep["movers_7d"]}
    assert moves[333] == 1 and moves[111] == 0 and moves[222] == 0
    s = mod_usage.summary(rep)
    assert s["mods_in_use_today"] == 3 and s["top"][0][0] == 111


def test_fingerprints_survive_a_restart(conn, monkeypatch):
    from launcherdb import scum_master
    monkeypatch.setattr(scum_master, "_seen", scum_master.collections.deque([{"aaa"}, {"bbb", "ccc"}], maxlen=6))
    scum_master._save_seen()
    monkeypatch.setattr(scum_master, "_seen", scum_master.collections.deque(maxlen=6))
    scum_master._load_seen()
    assert list(scum_master._seen) == [{"aaa"}, {"bbb", "ccc"}]


def test_scum_frozen_cleanup(conn):
    from launcherdb import db, scum_cleanup
    ref = scum_cleanup.REFERENCE
    h = dt.timedelta(hours=2)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        cur.execute("DELETE FROM check_totals")
        cur.execute("DELETE FROM scan_runs")
        cur.execute("DELETE FROM meta WHERE key = %s", (scum_cleanup.META_KEY,))
        ids = []
        for i in range(2):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('scum', %s, 7002, now(), now()) RETURNING id""", (f"10.6.0.{i + 1}",))
            ids.append(cur.fetchone()[0])
        checks = {ref - h: (5, 9), ref: (4, 7), ref + h: (4, 7), ref + 2 * h: (4, 7), ref + 3 * h: (6, 7)}
        for at, counts in checks.items():
            for sid, n in zip(ids, counts):
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, %s, %s, true)""", (sid, at, n, n))
            cur.execute("""INSERT INTO check_totals (checked_at, kind, dim, value, servers, answered, with_players,
                               players, claimed_players, steam_players, queued)
                           VALUES (%s, 'all', 'all', 'all', 2, 2, 2, %s, %s, %s, 0)""", (at, sum(counts), sum(counts),
                                                                                    sum(counts)))
            cur.execute("INSERT INTO scan_runs (kind, started_at, finished_at) VALUES ('light', %s, %s)",
                        (at + dt.timedelta(seconds=0.02), at + dt.timedelta(seconds=5)))
    conn.commit()
    rep = scum_cleanup.run(conn)
    assert rep["checks"] == [(ref + h).strftime("%H:%M"), (ref + 2 * h).strftime("%H:%M")]
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT checked_at FROM player_checks ORDER BY 1")
        assert [r[0] for r in cur.fetchall()] == [ref - h, ref, ref + 3 * h]
        cur.execute("SELECT count(*) FROM check_totals")
        assert cur.fetchone()[0] == 3
        cur.execute("SELECT count(*) FILTER (WHERE error LIKE 'list stale%%') FROM scan_runs")
        assert cur.fetchone()[0] == 2
    assert db.meta_get(conn, scum_cleanup.META_KEY)


def test_bm_candidates_respect_min_peak(conn, monkeypatch):
    from launcherdb import battlemetrics, config
    with conn.cursor() as cur:
        cur.execute("DELETE FROM server_snapshots")
        cur.execute("DELETE FROM servers WHERE ip << '10.5.0.0/24'")
        for i, peak in enumerate([3, 12]):
            cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, trust_score)
                           VALUES ('asa', %s, 7777, 7777, now(), now(), 95) RETURNING id""", (f"10.5.0.{i + 1}",))
            sid = cur.fetchone()[0]
            cur.execute("INSERT INTO server_snapshots (server_id, date, players_peak) VALUES (%s, current_date, %s)",
                        (sid, peak))
    conn.commit()
    monkeypatch.setattr(config, "BM_MIN_PEAK", 1)
    assert {k[0] for k in battlemetrics.candidates(conn)} >= {"10.5.0.1", "10.5.0.2"}
    monkeypatch.setattr(config, "BM_MIN_PEAK", 10)
    got = {k[0] for k in battlemetrics.candidates(conn)}
    assert "10.5.0.2" in got and "10.5.0.1" not in got


@pytest.mark.asyncio
async def test_suspect_list_probe(conn, monkeypatch):
    import json
    from launcherdb import a2s, probe_lists
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        for ip, port, steam in (("10.90.0.1", 1, 0), ("10.90.0.1", 2, 0), ("10.90.0.2", 1, 0), ("10.90.0.3", 1, 60)):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                           VALUES ('dayz', %s, %s, now(), now(), 'probe') RETURNING id""", (ip, port))
            sid = cur.fetchone()[0]
            for h in range(8):
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, %s, 60, true)""", (sid, now - dt.timedelta(hours=h), steam))
    conn.commit()
    calls = {}

    async def info(ip, port, timeout=2.5):
        if ip == "10.90.0.2":
            raise TimeoutError
        return a2s.ServerInfo("x", "m", "rust", "Rust", 0, 60, 100, 0, "d", "l", False, True, "1")

    async def players(ip, port, timeout=2.5):
        n = calls[(ip, port)] = calls.get((ip, port), 0) + 1
        moved = 0.0 if ip == "10.90.0.1" else 0.0 if n == 1 else probe_lists.PROBE_GAP
        return [a2s.Player(f"secretname{i}", 0, 100.0 + 200 * i + moved) for i in range(60)]

    monkeypatch.setattr(a2s, "query_info", info)
    monkeypatch.setattr(a2s, "query_players", players)
    monkeypatch.setattr(probe_lists, "PROBE_GAP", 5)
    monkeypatch.setattr(probe_lists, "PROBE_TRIES", 1)
    rep = await probe_lists.run(conn)
    assert set(rep["groups"]) == {"10.90.0.1", "single", "control"}
    assert rep["groups"]["10.90.0.1"]["any_time_frozen"] == 1.0
    assert rep["groups"]["control"]["any_time_advanced"] == 1.0
    assert rep["groups"]["control"]["answered_twice"] == 1
    assert rep["groups"]["single"]["answered"] == 0
    assert len(rep["per_server"]) == 3 and "secretname" not in json.dumps(rep)


@pytest.mark.asyncio
async def test_rust_rules_probe(conn, monkeypatch):
    import json
    from launcherdb import a2s, probe_rust_rules as p
    with conn.cursor() as cur:
        for ip, players in (("10.92.0.1", 300), ("10.92.0.2", 5), ("10.92.0.3", 0)):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('rust', %s, 1, now(), now()) RETURNING id""", (ip,))
            cur.execute("""INSERT INTO server_current (server_id, checked_at, ip, query_port, online, players)
                           VALUES (%s, now(), %s, 1, true, %s)""", (cur.fetchone()[0], ip, players))
    conn.commit()
    asked = Counter()

    async def rules(ip, port, timeout=2.5):
        asked[ip] += 1
        if ip == "10.92.0.3":
            raise TimeoutError
        up = b"1000" if asked[ip] == 1 else b"1180"
        return [(b"fps", b"60"), (b"fps_avg", b"58.5"), (b"uptime", up), (b"url", b"https://www.shop.example/x"),
                (b"description_1", b".gg/abc"), (b"description_0", b"Join discord")]
    monkeypatch.setattr(a2s, "query_rules", rules)
    monkeypatch.setattr(p, "GAP", 0)
    monkeypatch.setattr(p, "SIZES", {"busiest": 1, "with_players": 5, "empty": 5})
    r = await p.run(conn)
    json.dumps(r)
    g = r["groups"]
    assert [g[k]["asked"] for k in g] == [1, 1, 1] and g["empty"]["errors"] == {"TimeoutError": 1}
    assert g["busiest"]["discord_new"] == 1 and g["busiest"]["numbers"]["fps_avg"]["median"] == 58.5
    assert r["change_between_rounds"]["uptime"]["median"] == 180
    assert r["website_hosts"] == [("shop.example", 2)] and "description_N" in dict(r["keys"])
    assert "description_N" not in r["samples"]


def test_rust_details(conn, monkeypatch):
    from launcherdb import a2s, config, rust_details as rd, steam
    from launcherdb.scan import Result, _write_results
    d = rd.parse({"description_1": "at discord.gg/", "description_2": "Abc", "description_0": "<color=red>Hi</color>\\nJoin ",
                  "url": "www.my-shop.gg/x", "headerimage": "javascript:alert(1)", "world.size": "42", "world.seed": "77",
                  "level_url": "https://maps.rustmaps.com/291/x", "fps": "60", "uptime": "253676.48", "pve": "False"})
    assert d["description"] == "Hi\nJoin at discord.gg/Abc" and d["discord"] == "discord.gg/Abc"
    assert d["website"] == "https://www.my-shop.gg/x" and d["header_image"] is None and d["world_size"] is None
    assert (d["world_seed"], d["uptime_s"], d["pve"]) == (77, 253676, False)
    assert rd.parse({"url": "https://discord.gg/Q1"})["website"] is None
    assert rd.parse({"url": "https://discord.gg/Q1"})["discord"] == "discord.gg/Q1"
    assert rd.parse({"url": "https://shockbyte.com"})["website"] is None and rd.parse({"url": "1"})["website"] is None

    monkeypatch.setattr(config, "IS_RUST", True)
    now = dt.datetime(2026, 12, 14, 14, 0, tzinfo=dt.timezone.utc)

    def check(details, hours):
        s = steam.ListedServer("10.93.0.1", 28015, 28015, "1", "Rusty", "Procedural Map", "1", 5, 60, "")
        i = a2s.ServerInfo("Rusty", "Procedural Map", "rust", "Rust", 0, 5, 60, 0, "d", "l", False, True, "1", game_port=28015)
        r = Result(s, info=i, details=details)
        at = now + dt.timedelta(hours=hours)
        _write_results(conn, [r], at, with_mods=False)
        rep = rd.store(conn, [r], at)
        with conn.cursor() as cur:
            cur.execute("SELECT discord FROM servers WHERE id = %s", (r.server_id,))
            return rep, cur.fetchone()[0]
    rep, link = check(d, 0)
    assert (rep["read"], rep["changed"], rep["servers"], link) == (1, 1, 1, "discord.gg/Abc")
    rep, link = check(d | {"fps": 20}, 2)
    assert rep["changed"] == 0                                             # only the frame rate moved
    rep, link = check(None, 4)
    assert rep["read"] == 0 and link == "discord.gg/Abc"                   # empty server, not asked: link kept
    rep, link = check(d | {"discord": None, "fps": 60}, 6)
    assert link is None and rep["today"] == {"servers": 1, "with_3_checks": 1, "slowed_down": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT checks, fps_min, fps_max, fps_sum FROM rust_performance")
        assert cur.fetchall() == [(3, 20, 60, 140)]


def test_connected_time_report(conn, monkeypatch):
    from launcherdb import config, conn_times, db
    from launcherdb.a2s import Player
    from launcherdb.playerlist import ListSummary
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    short = ListSummary.of([Player("", 0, 60.0 * i) for i in range(1, 101)])      # median 50.5 min
    long = ListSummary.of([Player("", 0, 3600.0 * 60 + i) for i in range(100)])   # 60 hours
    assert short.median == 3030 and ListSummary.of([]).median is None
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        for ip, steam, plist in (("10.91.0.1", 95, short), ("10.91.0.2", 0, long)):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, current_name)
                           VALUES ('dayz', %s, 1, now(), now(), 'times') RETURNING id""", (ip,))
            sid = cur.fetchone()[0]
            for h in range(4):
                monkeypatch.setattr(config, "IS_RUST", h < 3)    # other games don't store it
                db.record_check(cur, sid, now - dt.timedelta(hours=h), steam, 100, 200, True,
                                "times", "m", "1", None, False, plist=plist)
        cur.execute("SELECT count(list_median), count(*) FROM player_checks")
        assert cur.fetchone() == (6, 8)
    conn.commit()
    r = conn_times.run_and_log(conn, now)
    assert r["checks"] == 3 and r["groups"]["normal"]["above_h"]["3"] == [0, 0]
    assert r["groups"]["suspect"]["above_h"]["48"] == [1, 100]
    assert r["suspects"][0][:4] == ["10.91.0.2:1", 100, 0, 60.0]

    # and it runs after each Rust check
    from launcherdb import scan
    ran = []
    monkeypatch.setattr(config, "IS_RUST", True)
    monkeypatch.setattr(conn_times, "run_and_log", lambda c: ran.append(1))
    scan.analyse(conn)
    assert ran == [1]


def test_flat_counts(conn):
    from launcherdb import config, current, flat_counts, scan
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    h = dt.timedelta(hours=1)
    series = {   # name: (slots, players at each 2-hourly check, newest first)
        "flat": (128, [125 if i % 10 else 0 for i in range(40)]),            # now and then 0, else always 125
        "over": (10, [128, 0, 126, 128, 0]),                                 # 128 players on 10 slots
        "busy": (128, [90 + (i * 7) % 30 if i % 12 < 8 else 40 + i % 9 for i in range(40)]),   # quieter at night
        "full evenings": (64, [64 if i % 12 < 4 else 20 + i % 12 for i in range(40)]),
        "small": (64, [2] * 40),
        "new": (64, [50] * 20),                                              # flat, but under two days
        "trusted": (64, [50] * 40),
        "never empties": (128, [115 + (i * 5) % 13 for i in range(40)]),     # moves, but never drops
        "night dip": (128, [115 + (i * 5) % 13 if i % 12 else 60 for i in range(40)]),
    }
    ids = {}

    def check(sid, at, slots, p):
        cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, max_players, online)
                       VALUES (%s, %s, %s, %s, true)""", (sid, at, p, slots))
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        for n, (name, (slots, ps)) in enumerate(series.items()):
            cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name,
                               override) VALUES ('dayz', %s, 1, 1, now(), now(), %s, %s) RETURNING id""",
                        (f"10.77.0.{n + 1}", name, "genuine" if name == "trusted" else None))
            ids[name] = cur.fetchone()[0]
            for i, p in enumerate(ps):
                check(ids[name], now - 2 * i * h, slots, p)

    def marked():
        with conn.cursor() as c2:
            c2.execute("SELECT current_name FROM servers WHERE excluded = 'flat_count'")
            return {r[0] for r in c2.fetchall()}
    conn.commit()
    assert flat_counts.evaluate(conn, now) == {"marked": 3, "newly_marked": 3, "restored": 0}
    assert marked() == {"flat", "over", "never empties"}
    current.refresh(conn, now)
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM server_current WHERE server_id = ANY(%s)", (list(ids.values()),))
        assert {r[0] for r in cur.fetchall()} == set(series) - {"flat", "over", "never empties"}
        for i in range(1, 60):                                               # its numbers start to move
            check(ids["flat"], now + 2 * i * h, 128, 20 + (i * 7) % 60)
            check(ids["never empties"], now + 2 * i * h, 128, 30 + (i * 7) % 90)
    conn.commit()
    r = flat_counts.evaluate(conn, now + 118 * h)
    assert r["restored"] == 2 and marked() == {"over"}
    # runs for SCUM only, as part of every analysis
    ran = []
    import pytest
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(flat_counts, "evaluate", lambda c: ran.append(1))
        scan.analyse(conn)
        assert ran == []
        mp.setattr(config, "IS_SCUM", True)
        scan.analyse(conn)
        assert ran == [1]


def test_left_out_report_and_list_info(conn, monkeypatch):
    import json

    from launcherdb import config, current, left_out, scan, steam
    VORTEX = "PAIDAAwAALKvsAMSA6QBB4ACAzQeAgAAIKQBAAADAgQAiwGkAaQBpAEHAAFBAJSkAxIYKoCAAQcFMhSTHA=="
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        ids = {}
        for n, (name, players, own, online, trust, excluded) in enumerate([
            ("In feed", 9, 9, True, 90, None), ("Silent", 300, None, False, 90, None), ("Twin", 40, 40, True, 90, None),
            ("Shady", 30, 30, True, 20, None), ("Hidden", 20, 20, True, 90, "fake_network"), ("Empty", 0, None, False, 90, None),
        ]):
            cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name,
                               trust_score, excluded) VALUES ('dayz', %s, 1, 2, now(), now(), %s, %s, %s) RETURNING id""",
                        (f"10.66.0.{n + 1}", name, trust, excluded))
            ids[name] = cur.fetchone()[0]
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                           VALUES (%s, %s, %s, %s, %s)""", (ids[name], now, players, own, online))
        cur.execute("UPDATE servers SET main_server_id = %s WHERE id = %s", (ids["In feed"], ids["Twin"]))
    conn.commit()
    current.refresh(conn, now)
    r = left_out.run_and_log(conn)
    assert {k: (v["servers"], v["steam_players"]) for k, v in r.items()} == {
        "duplicate": (1, 40), "low trust": (1, 30), "excluded:fake_network": (1, 20)}
    assert r["duplicate"]["top"][0][4:] == ["10.66.0.1:2", "In feed", 9]
    # 7 Days to Die: settings from the list entry reach the API table
    for k, v in {"IS_SDTD": True, "IS_DAYZ": False, "WANTS_SETTINGS": True, "GAME": "7dtd"}.items():
        monkeypatch.setattr(config, k, v)
    at = now + dt.timedelta(hours=2)
    scan._write_results(conn, [scan.Result(steam.ListedServer("10.66.1.1", 26900, 26900, None, "World", "navezgane",
                                                              "01.03.50", 5, 42, VORTEX))], at, with_mods=False)
    current.refresh(conn, at)
    with conn.cursor() as cur:
        cur.execute("SELECT list_info FROM server_current WHERE name = 'World'")
        info = cur.fetchone()[0]
    assert info["day"] == 148 and info["xp"] == 75 and json.dumps(info)


def test_same_name_servers_with_different_counts_are_not_duplicates(conn):
    from launcherdb import analysis
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    counts = {"a": [31, 40, 35, 28], "b": [13, 22, 19, 9], "c": [31, 41, 35, 28], "d": [0, 0, 0, 0]}   # c: a listed twice
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        ids = {}
        for n, (k, series) in enumerate(counts.items()):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, last_answered, current_name, map_name)
                           VALUES ('dayz', '10.55.0.1', %s, now(), now(), now(), 'NORTHWIND Chernarus', 'x') RETURNING id""", (n + 1,))
            ids[k] = cur.fetchone()[0]
            for i, p in enumerate(series):
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players, online)
                               VALUES (%s, %s, %s, %s, 60, true)""", (ids[k], now - dt.timedelta(hours=2 * i), p, p))
    conn.commit()
    analysis.run(conn, now)
    with conn.cursor() as cur:
        cur.execute("SELECT id, main_server_id FROM servers WHERE id = ANY(%s)", (list(ids.values()),))
        main = dict(cur.fetchall())
    assert main[ids["b"]] is None                       # its own server
    twins = {ids["a"], ids["c"]}
    assert sum(main[i] is None for i in twins) == 1 and main[ids["d"]] in twins


@pytest.mark.asyncio
async def test_hidden_names_are_counted_but_never_stored(conn, monkeypatch):
    from launcherdb import a2s, config, name_counts, steam
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    own = {"1.1.1.1": 21, "2.2.2.2": 90, "3.3.3.3": None}      # genuine, inflated, no answer
    hidden = [steam.ListedServer(ip, 27016, 2302, None, "生存", "enoch", "", 20, 100, "") for ip in own]
    hidden.append(steam.ListedServer("4.4.4.4", 27016, 2302, None, "空", "enoch", "", 0, 100, ""))
    asked = []

    async def fake_info(host, port, timeout=2.5):
        asked.append(host)
        if own[host] is None:
            raise a2s.A2SError("down")
        return a2s.ServerInfo("生存", "enoch", "dayz", "DayZ", 0, own[host], 100, 0, "d", "l", False, True, "1")

    async def no_list(host, port, timeout=2.5):
        raise a2s.A2SError("no list")

    monkeypatch.setattr(a2s, "query_info", fake_info)
    monkeypatch.setattr(a2s, "query_players", no_list)
    rep = await name_counts.count(conn, hidden, now)
    assert "4.4.4.4" not in asked                              # empty: not asked
    assert (rep["hidden"], rep["with_players"], rep["genuine"], rep["genuine_players"]) == (4, 3, 1, 20)
    assert rep["last_24h"] == {"checks": 1, "avg_genuine": 1, "avg_players": 20, "peak_players": 20}
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM servers")
        assert cur.fetchone()[0] == 0


@pytest.mark.asyncio
async def test_hidden_scum_names_drop_obvious_fakes(conn, monkeypatch):
    from launcherdb import config, name_counts, steam
    monkeypatch.setattr(config, "IS_SCUM", True)
    monkeypatch.setattr(config, "LIST_ONLY", True)
    monkeypatch.setattr(name_counts, "_history", {})
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def srv(ip, players, slots=128):
        return steam.ListedServer(ip, 7000, 7000, None, "生存", "", "", players, slots, "")

    for i in range(20):
        rep = await name_counts.count(conn, [srv("1.1.1.1", 30 + i), srv("2.2.2.2", 125), srv("3.3.3.3", 128, 10)],
                                      now + dt.timedelta(minutes=30 * i))
        assert rep["genuine"] == (2 if i < 19 else 1)          # flat count spotted at 20 checks
    assert rep["genuine_players"] == 49 and rep["confirmed"] is False
    await name_counts.count(conn, [srv("1.1.1.1", 5)], now + dt.timedelta(hours=11))
    assert set(name_counts._history) == {"1.1.1.1:7000"}


def _answered(ip, name="My DayZ Server", port=27016, players=5, slots=60, mods=None, keywords="battleye,etm2.0", **kw):
    from launcherdb import a2s, scan, steam
    info = a2s.ServerInfo(name, "enoch", "dayz", "DayZ", 0, players, slots, 0, "d", "l", False, True,
                          kw.get("version", "1.28"), keywords=keywords)
    return scan.Result(steam.ListedServer(ip, port, 2302, kw.get("steam_id"), name, "enoch", "1.28", players, slots, ""),
                       info, mods=mods, mods_source="a2s" if mods is not None else None)


def test_change_history_records_real_changes_only(conn):
    from launcherdb import changes, scan
    t = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=20)

    def check(hours, *res):
        at = t + dt.timedelta(hours=hours)
        scan._write_results(conn, list(res), at, with_mods=True)
        return changes.record(conn, list(res), at)

    rep = check(0, _answered("1.1.1.1", mods=[(1, "a"), (2, "b")]))
    assert (rep["first_seen"], rep["changes"]) == (1, 0)
    # clock and count in the name, players, load order: no change
    rep = check(1, _answered("1.1.1.1", name="My DayZ Server 12:30", players=9, mods=[(2, "b"), (1, "a")]))
    assert rep["changes"] == 0
    rep = check(2, _answered("1.1.1.1", slots=80, mods=[(2, "b"), (3, "c")], keywords="battleye,etm4.0"))
    assert rep["fields"] == {"slots": 1, "day_speed": 1, "mods": 1}
    # mods and tags not read this time, then no answer at all: nothing lost, nothing logged
    assert check(3, _answered("1.1.1.1", slots=80, keywords=""))["changes"] == 0
    quiet = _answered("1.1.1.1")
    quiet.info = None
    assert check(4, quiet)["changes"] == 0
    assert check(5, _answered("1.1.1.1", slots=80, mods=[(2, "b"), (3, "c")], keywords="battleye,etm4.0"))["changes"] == 0
    with conn.cursor() as cur:
        cur.execute("SELECT field, old_value, new_value FROM server_changes ORDER BY field")
        assert cur.fetchall() == [("day_speed", 2.0, 4.0), ("mods", [1], [3]), ("slots", 60, 80)]
    # a value that keeps flipping stops adding rows
    got = [check(6 + i, _answered("1.1.1.1", slots=60 if i % 2 else 100, keywords=""))["changes"] for i in range(8)]
    assert got == [1, 1, 1, 1, 1, 0, 0, 0]


def test_moved_servers_are_paired_but_not_joined(conn):
    from launcherdb import moves, scan
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def check(days, *res):
        scan._write_results(conn, list(res), now - dt.timedelta(days=days), with_mods=True)

    m = [(1, "a"), (2, "b"), (3, "c")]
    stay = _answered("9.9.9.9", name="Another Server Entirely", mods=m)
    twins = [_answered("7.7.7.7", name="Rented Default Name"), _answered("7.7.7.8", name="Rented Default Name")]
    check(5, _answered("1.1.1.1", mods=m), stay, *twins)
    check(4, _answered("1.1.1.1", mods=m), stay, twins[0])
    # moved to a new host; one twin left and a third copy of the default name appeared
    check(3, _answered("2.2.2.2", mods=m), stay, twins[0], _answered("8.8.8.8", name="Rented Default Name"))
    check(0, _answered("2.2.2.2", mods=m), stay, twins[0], _answered("8.8.8.8", name="Rented Default Name"))
    rep = moves.run(conn, now)
    assert (rep["found_now"], rep["strong"], rep["old_returned"]) == (1, 1, 0)
    assert rep["examples"][0][1:3] == ["1.1.1.1:27016", "2.2.2.2:27016"]
    assert not moves.due(conn, now + dt.timedelta(hours=5)) and moves.due(conn, now + dt.timedelta(hours=6))
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM servers")
        assert cur.fetchone()[0] == 6                      # still separate servers
    # the old address comes back: the match was wrong
    scan._write_results(conn, [_answered("1.1.1.1", mods=m), _answered("2.2.2.2", mods=m)],
                        now + dt.timedelta(hours=1), with_mods=True)
    assert moves.run(conn, now + dt.timedelta(hours=1))["old_returned"] == 1


def test_mod_lists_keep_one_row_while_unchanged(conn):
    from launcherdb import db
    d = dt.date(2026, 12, 10)
    day = dt.timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       VALUES ('dayz', '10.41.0.1', 2302, now(), now()) RETURNING id""")
        sid = cur.fetchone()[0]

        def rec(n, ids, hashes=None):
            db.record_mods(cur, sid, d + n * day, [(i, "m") for i in ids], "a2s", hashes, [])

        def rows():
            cur.execute("SELECT from_date - %s, to_date - %s, mod_ids, hashes FROM server_mod_lists ORDER BY 1", (d, d))
            return cur.fetchall()

        def on(n):
            cur.execute("SELECT mod_id FROM server_mods_on(%s) ORDER BY load_order", (d + n * day,))
            return [r[0] for r in cur.fetchall()]
        for n in (0, 0, 1, 2):
            rec(n, [5, 3, 5], [50, 30, 50])                    # listed twice: kept once
        assert rows() == [(0, 2, [5, 3], [50, 30])]
        rec(2, [5, 4], [50, 40])                               # changed later the same day
        assert rows() == [(0, 1, [5, 3], [50, 30]), (2, 2, [5, 4], [50, 40])]
        rec(2, [4], [40])                                      # and again: the day's last list counts
        rec(3, [4], [41])                                      # same mods, new version
        rec(6, [4], [41])                                      # not read for two days: no claim about them
        rec(7, [])                                             # mods removed
        assert rows() == [(0, 1, [5, 3], [50, 30]), (2, 2, [4], [40]), (3, 3, [4], [41]), (6, 6, [4], [41]),
                          (7, 7, [], None)]
        assert [on(n) for n in range(8)] == [[5, 3], [5, 3], [4], [4], [], [], [4], []]


def test_old_mod_rows_are_copied_exactly_once(conn):
    import random

    from launcherdb import db
    rnd = random.Random(4)
    d = dt.date(2026, 12, 1)
    want = {}
    with conn.cursor() as cur:
        cur.execute("INSERT INTO mods (workshop_id) SELECT generate_series(1, 999)")
        for i in range(30):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                           VALUES ('dayz', %s, 2302, now(), now()) RETURNING id""", (f"10.42.0.{i + 1}",))
            sid = cur.fetchone()[0]
            lst = [(m, rnd.choice([None, m * 10])) for m in rnd.sample(range(1, 40), 6)]
            for n in range(14):
                if rnd.random() < 0.15:
                    continue                                   # not read that day
                if rnd.random() < 0.2:
                    lst = lst[1:] + [(rnd.randrange(100, 999), 7)]
                want[(sid, d + dt.timedelta(days=n))] = list(lst)
                for o, (m, h) in enumerate(lst):
                    cur.execute("""INSERT INTO server_mods (server_id, mod_id, date, load_order, source, hash)
                                   VALUES (%s, %s, %s, %s, 'a2s', %s)""", (sid, m, d + dt.timedelta(days=n), o, h))
    conn.commit()
    n = db.migrate_mod_lists(conn)
    assert 30 < n < len(want) / 2
    got = {}
    with conn.cursor() as cur:
        for k in range(14):
            day = d + dt.timedelta(days=k)
            cur.execute("SELECT server_id, mod_id, hash FROM server_mods_on(%s) ORDER BY server_id, load_order", (day,))
            for sid, m, h in cur.fetchall():
                got.setdefault((sid, day), []).append((m, h))
        cur.execute("SELECT count(*) FROM server_mods")
        assert cur.fetchone()[0] == sum(map(len, want.values()))   # the old table is left alone
    assert got == want
    assert db.migrate_mod_lists(conn) is None


def test_quick_and_busy_checks_never_block_a_regular_one():
    """A regular check that finds another running is skipped, so nothing may start in the 5 minutes
    before one (a quick check takes up to 2), and no two at the same minute."""
    from launcherdb import config
    from launcherdb.main import triggers
    regular = {"dayz": "7 4 * * *; 37 */2 * * *", "rust": "47 5 * * *; 7 1-23/2 * * *",
               "7dtd": "17 7 * * *; 37 1-23/2 * * *"}

    def minutes(crons):
        out, start = [], dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)
        for t in triggers(crons):
            at = t.get_next_fire_time(None, start)
            while at < start + dt.timedelta(days=1):
                out.append(int((at - start).total_seconds() // 60))
                at = t.get_next_fire_time(at, at + dt.timedelta(seconds=1))
        return out
    for game, crons in regular.items():
        reg = minutes(crons)
        between = minutes(config._QUICK_CHECKS[game]) + minutes(config._BUSY_CHECKS[game])
        assert len(between) == len(set(between)), game
        assert not [(q, r) for q in between for r in reg if 0 <= (r - q) % 1440 < 5], game
        every = sorted(set(between + reg))
        gaps = [b - a for a, b in zip(every, every[1:])]
        assert max(gaps) <= (50 if game == "dayz" else 20), (game, max(gaps))
        assert sum(g == 10 for g in gaps) / len(gaps) > 0.8, game


def test_uptime_from_live_checks(conn, monkeypatch):
    import asyncio

    from launcherdb import a2s, config, scan, uptime
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    t0 = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(days=2)
    alive = set()

    async def info(ip, port, timeout=2.5):
        if ip not in alive:
            raise TimeoutError
        return a2s.ServerInfo("x", "enoch", "dayz", "DayZ", 0, 0, 60, 0, "d", "l", False, True, "1")
    monkeypatch.setattr(a2s, "query_info", info)

    def regular(hours, up=(), listed_down=(), steam_only=()):
        res = [_answered(ip, name="Server " + ip) for ip in up]
        for ip in (*listed_down, *steam_only):
            r = _answered(ip, name="Server " + ip, players=7 if ip in steam_only else 0)
            r.info = None
            res.append(r)
        at = t0 + dt.timedelta(hours=hours)
        scan._write_results(conn, res, at, with_mods=False)
        return asyncio.run(uptime.after_regular(conn, res, at))

    def outages(ip):
        with conn.cursor() as cur:
            cur.execute("""SELECT started_at, ended_at FROM server_outages o JOIN servers s ON s.id = o.server_id
                           WHERE host(s.ip) = %s ORDER BY 1""", (ip,))
            return [tuple(x and (x - t0).total_seconds() / 3600 for x in r) for r in cur.fetchall()]
    a, b, c, d = "1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"
    from launcherdb import db
    db.meta_set(conn, "uptime_wide_ask", uptime.BACKFILL_VERSION)
    assert regular(0, up=(a, b, c), steam_only=(d,))["new"] == 3            # d never answered: not tracked
    alive.add(b)
    r = regular(2, up=(a,), listed_down=(c,), steam_only=(d,))              # b unlisted but answers
    assert (r["unlisted"], r["unlisted_up"], r["missed_once"], r["went_down"]) == (1, 1, 1, 0)
    assert regular(4, up=(a, c))["went_down"] == 0 and outages(c) == []     # one miss isn't an outage
    alive.clear()
    regular(6, up=(a,), listed_down=(c,))                                   # b now gone for real
    r = regular(8, up=(a,), steam_only=(c,))                                # Steam shows players on c: up
    assert r["went_down"] == 1 and outages(b) == [(6, None)] and outages(c) == []
    regular(10, up=(a, b))
    assert outages(b) == [(6, 10)]
    # quick checks: two misses there count as well
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM servers WHERE host(ip) = %s", (a,))
        aid = cur.fetchone()[0]
    down = _answered(a)
    down.info = None
    for m in (10, 20):
        uptime.after_quick(conn, [(aid, down, 5)], t0 + dt.timedelta(hours=10, minutes=m), "busy")
    uptime.after_quick(conn, [(aid, _answered(a), 5)], t0 + dt.timedelta(hours=11), "busy")
    assert [round(x, 2) for x in outages(a)[0]] == [10.17, 11]
    uptime.after_quick(conn, [(aid, down, None)], t0 + dt.timedelta(hours=11.2), "busy")   # doesn't answer us anyway
    uptime.after_quick(conn, [(aid, down, None)], t0 + dt.timedelta(hours=11.4), "busy")
    assert len(outages(a)) == 1


def test_uptime_ignores_a_check_where_most_go_quiet(conn):
    from launcherdb import uptime
    t = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       SELECT 'dayz', ('10.50.0.' || g)::inet, 1, now(), now() FROM generate_series(1, 100) g RETURNING id""")
        ids = [r[0] for r in cur.fetchall()]
    h = dt.timedelta(hours=1)
    uptime.observe(conn, t, dict.fromkeys(ids, True), set(ids), "quick")
    for n in (1, 2):
        assert uptime.observe(conn, t + n * h, {s: i < 60 for i, s in enumerate(ids)}, set(ids), "quick")["ignored"]
    r = uptime.observe(conn, t + 3 * h, {s: i < 95 for i, s in enumerate(ids)}, set(ids), "quick")
    assert (r["missed_once"], r["went_down"]) == (5, 0)
    assert uptime.observe(conn, t + 4 * h, {s: i < 95 for i, s in enumerate(ids)}, set(ids), "quick")["went_down"] == 5


def test_uptime_figures():
    from launcherdb.uptime import summary
    now = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    s = summary(now - 48 * h, [(now - 30 * h, now - 23 * h), (now - 6 * h, None)], now, "list")
    assert (s["percent1d"], s["percent7d"], s["percent30d"]) == (70.83, 72.92, 72.92)
    assert s["daysCovered"] == 2 and s["lastOutage"]["to"] is None and s["lastOutage"]["minutes"] == 360
    assert summary(now - 5 * h, [], now)["percent7d"] is None              # too early to say
    assert summary(now - 90 * 24 * h, [], now) | {"basis": 0} == {
        "percent1d": 100, "percent7d": 100, "percent30d": 100, "daysCovered": 30, "outages30d": 0,
        "lastOutage": None, "basis": 0}


def test_uptime_history_matches_live_rule(conn):
    """The start from stored checks gives the same outages as living through them."""
    import random

    from launcherdb import uptime
    rnd = random.Random(7)
    t0 = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
    times = [t0 + dt.timedelta(hours=2 * i) for i in range(60)]
    with conn.cursor() as cur:
        cur.execute("DELETE FROM player_checks")
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       SELECT 'dayz', ('10.51.0.' || g)::inet, 1, now(), now() FROM generate_series(1, 120) g RETURNING id""")
        ids = [r[0] for r in cur.fetchall()]
        ups = {}
        state = dict.fromkeys(ids, True)
        for i, t in enumerate(times):
            for s in ids:
                if i and rnd.random() < (0.04 if state[s] else 0.4):
                    state[s] = not state[s]
                up = state[s] and not (i == 30 and s % 2)                  # check 30: half go quiet
                ups[(i, s)] = up
                cur.execute("INSERT INTO player_checks (server_id, checked_at, online) VALUES (%s, %s, %s)", (s, t, up))
    conn.commit()
    for i, t in enumerate(times):
        uptime.observe(conn, t, {s: ups[(i, s)] for s in ids}, set(ids), "quick")

    def everything():
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM server_uptime ORDER BY 1")
            a = cur.fetchall()
            cur.execute("SELECT * FROM server_outages ORDER BY 1, 2")
            return a, cur.fetchall()
    live = everything()
    assert len(live[1]) > 50
    with conn.cursor() as cur:
        cur.execute("DELETE FROM server_uptime")
        cur.execute("DELETE FROM server_outages")
    conn.commit()
    r = uptime.backfill(conn)
    assert len(r["ignored"]) == 1 and everything() == live and uptime.backfill(conn) is None


def test_uptime_unlisted_is_unknown_in_stored_checks():
    from launcherdb.uptime import streaks
    t = [dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc) + dt.timedelta(hours=2 * i) for i in range(30)]
    good = [True] * 30
    # up, unlisted for a while, back: no outage; then listed but silent twice: one
    ups = set(range(30)) - {5, 6, 7, 20, 21}
    assert streaks(t, ups, [], good, set(range(30)) - {5, 6, 7})[3] == [(t[20], t[22])]
    assert len(streaks(t, ups, [], good)[3]) == 2                    # SCUM, ARK: not on the list counts
    # not listed since: gone if over a day, else no opinion yet
    assert streaks(t, set(range(10)), [], good, set(range(10)))[1:] == (t[10], t[10], [(t[10], None)])
    assert streaks(t, set(range(25)), [], good, set(range(25)))[1:] == (None, None, [])


def test_uptime_first_check_corrects_servers_only_missing_from_the_list(conn, monkeypatch):
    import asyncio

    from launcherdb import a2s, config, scan, uptime
    monkeypatch.setattr(config, "QUERY_RATE", 0)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen)
                       SELECT 'dayz', ('10.52.0.' || g)::inet, 1, now(), now() FROM generate_series(1, 2) g RETURNING id""")
        up, gone = [r[0] for r in cur.fetchall()]
        was = now - dt.timedelta(days=3)
        for s in (up, gone):
            cur.execute("INSERT INTO server_uptime VALUES (%s, %s, %s, %s)", (s, now - dt.timedelta(days=9), was, was))
            cur.execute("INSERT INTO server_outages VALUES (%s, %s, NULL)", (s, was))
    conn.commit()

    async def info(ip, port, timeout=2.5):
        if ip != "10.52.0.1":
            raise TimeoutError
        return a2s.ServerInfo("x", "enoch", "dayz", "DayZ", 0, 3, 60, 0, "d", "l", False, True, "1")
    monkeypatch.setattr(a2s, "query_info", info)
    r = asyncio.run(uptime.after_regular(conn, [], now))
    assert (r["unlisted"], r["unlisted_up"], r["not_gone"], r["unlisted_players"]) == (2, 1, 1, 3)
    with conn.cursor() as cur:
        cur.execute("SELECT server_id, ended_at FROM server_outages")
        assert cur.fetchall() == [(gone, None)]
    r = asyncio.run(uptime.after_regular(conn, [], now + dt.timedelta(hours=2)))
    assert r["unlisted"] == 1 and "not_gone" not in r                # only once, then a day back


def test_weekly_mod_figures(conn, caplog):
    import json as _json
    import logging

    from launcherdb import mod_weekly
    from launcherdb.db import _store_list
    now = dt.datetime(2026, 12, 24, 18, 0, tzinfo=dt.timezone.utc)
    last, first = dt.date(2026, 12, 23), dt.date(2026, 12, 16)
    with conn.cursor() as cur:
        for m, title, status, created in ((1, "CF", "public", None), (2, "Winter", "public", None),
                                          (3, "Fading", "public", None), (4, "Fresh", "public", now - dt.timedelta(days=5)),
                                          (5, "Gone", "removed", None)):
            cur.execute("INSERT INTO mods (workshop_id, title, status, created_at) VALUES (%s, %s, %s, %s)",
                        (m, title, status, created))
        for i in range(61):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, trust_score, mods_outdated)
                           VALUES ('dayz', %s, 1, now(), %s, %s, %s) RETURNING id""",
                        (f"10.60.0.{i + 1}", now, 10 if i == 60 else 90, [1] if i in (3, 60) else None))
            sid = cur.fetchone()[0]                            # the last one isn't trusted: not counted
            _store_list(cur, sid, first, [1, 3] if i < 40 else [1], None, "a2s")
            if i < 50 or i == 60:
                _store_list(cur, sid, last, [1, 2] if i < 35 else [1, 4, 5] if i < 38 else [1], None, "a2s")
            for d, n in ((first, 2), (last, 10 if i < 35 else 0)):
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, %s, %s, true)""", (sid, dt.datetime.combine(d, dt.time(12), dt.timezone.utc), n, n))
    conn.commit()
    with caplog.at_level(logging.INFO):
        mod_weekly.run_and_log(conn, now)
        mod_weekly.run_and_log(conn, now + dt.timedelta(hours=2))    # same day: logged again, not redone
    lines = [r.getMessage() for r in caplog.records if "LAUNCHERDB_MODWEEKLY" in r.getMessage()]
    assert len(lines) == 2 and lines[0] == lines[1] and len(lines[0]) < 15000
    r = _json.loads(lines[0].split("MODWEEKLY ")[1])
    assert (r["now"]["servers"], r["before"]["servers"], r["read_both_days"]) == (50, 60, 50)
    assert (r["now"]["players"], r["before"]["players"]) == (350, 120)
    assert r["most_used"][0] == [1, "CF", 50, 60, 350, 120]
    assert [x[1] for x in r["gaining"]] == ["Winter"] and r["gaining"][0][6:] == [35, 0]     # CF: 100% both days
    assert [x[1] for x in r["losing"]] == ["Fading"] and r["losing"][0][6:] == [0, 40]
    assert r["players_up"][0][1] in ("CF", "Winter") and r["players_down"][0][1] == "Fading"
    assert [x[:3] for x in r["new_mods"]] == [[4, "Fresh", 3]]
    assert r["outdated"]["servers"] == 1 and (r["removed"]["mods"], r["removed"]["servers"]) == (1, 3)


def test_host_words_and_evidence():
    from launcherdb import hosts
    assert hosts.words("Nitrado.net DayZ Server 1234") == frozenset() == hosts.words("My Test Server | EU")
    assert "rearmed" in hosts.words("Rearmed EU4 | Solo Duo") and "сталкер" in hosts.words("[RU] Сталкер PvE")
    assert hosts.same_tenant("ScumChanSkiy", "SkumChanSkiy") and hosts.same_tenant("Steathy", "ScorchedSteathy")
    assert hosts.same_tenant("Rusty Bucket | EU", "Rusty Bucket Reborn") and not hosts.same_tenant("Cajun Island", "HAPPY ISLAND")
    old = {"map": "Chernarus", "slots": 60, "perspective": "3PP", "mods": [1, 2, 3]}
    assert hosts.evidence(old, old | {"mods": None}, 1, False, False) == []
    assert hosts.evidence(old, old | {"map": "Livonia", "mods": [7, 8, 9]}, 5, True, True) == [
        "map", "mods", "settings", "gap", "default_name"]


def test_host_turnover(conn, monkeypatch):
    from launcherdb import hosts
    from launcherdb.db import _store_list
    today = dt.date(2026, 12, 24)
    now = dt.datetime.combine(today, dt.time(1), dt.timezone.utc)
    start = dt.date(2026, 12, 8)
    span = [start + dt.timedelta(days=i) for i in range(16)]            # 8 to 23 December
    ids = {}
    with conn.cursor() as cur:
        cur.execute("INSERT INTO mods (workshop_id) SELECT generate_series(1, 9)")

        def server(key, ip, host, days, name, map_="enoch", slots=60, mods=(1, 2, 3)):
            """name, map, slots and mods can be functions of the day"""
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, trust_score)
                           VALUES ('dayz', %s, 1, %s, %s, 90) RETURNING id""",
                        (ip, dt.datetime.combine(days[0], dt.time(9), dt.timezone.utc),
                         dt.datetime.combine(days[-1], dt.time(9), dt.timezone.utc)))
            sid = ids[key] = cur.fetchone()[0]
            cur.execute("""INSERT INTO ip_info (ip, provider, provider_kind) VALUES (%s, %s, 'game_host')
                           ON CONFLICT DO NOTHING""", (ip, host))

            def at(v, d):
                return v(d) if callable(v) else v
            for d in days:
                n = at(name, d)
                cur.execute("""INSERT INTO server_snapshots (server_id, date, name, map, max_players, players_peak)
                               VALUES (%s, %s, %s, %s, %s, 3)""", (sid, d, n, at(map_, d), at(slots, d)))
                cur.execute("""INSERT INTO server_names (server_id, name, first_seen) VALUES (%s, %s, %s)
                               ON CONFLICT DO NOTHING""", (sid, n, dt.datetime.combine(d, dt.time(9), dt.timezone.utc)))
                _store_list(cur, sid, d, list(at(mods, d)), None, "a2s")
        cut = dt.date(2026, 12, 18)
        server("stays", "10.70.0.1", "HostA", span, "Rearmed Alpha")
        server("new", "10.70.0.2", "HostA", span[8:], "Bluebird Land")                    # 16 December
        server("gone", "10.70.0.3", "HostA", span[:11], "Oldtimers Camp")                 # last on the 18th
        server("too_soon", "10.70.0.4", "HostA", span[:14], "Quiet Since Yesterday")      # last on the 21st: counted
        server("resold", "10.70.0.5", "HostB", [d for d in span if not cut <= d < cut + dt.timedelta(days=2)],
               lambda d: "Wolfpack Chernarus" if d < cut else "Kittens Paradise",
               map_=lambda d: "chernarusplus" if d < cut else "enoch", mods=lambda d: (1, 2, 3) if d < cut else (7, 8, 9))
        server("default", "10.70.0.6", "HostB", span,
               lambda d: "Pirates Bay" if d < cut else "Nitrado.net DayZ Server" if d == cut else "Vikings Hall",
               slots=lambda d: 60 if d <= cut else 40)
        server("renamed", "10.70.0.7", "HostB", span, lambda d: "Sunrise Town" if d < cut else "Moonlight City")
        server("rebrand", "10.70.0.8", "HostB", span, lambda d: "Rusty Bucket" if d < cut else "Rusty Bucket Reborn", slots=99)
        server("rotates", "10.70.0.9", "HostB", span, lambda d: "Apples Farm" if d.day % 2 else "Oranges Farmhouse")
        server("left", "10.70.0.10", "HostB", span[:9], "Travellers Rest")
        server("arrived", "10.70.0.11", "HostA", span[9:], "Travellers Rest")
        cur.execute("""INSERT INTO server_moves (old_id, new_id, old_last_seen, new_first_seen, score, why, found_at)
                       VALUES (%s, %s, '2026-12-16 09:00+00', '2026-12-17 09:00+00', 90, '{}', now())""",
                    (ids["left"], ids["arrived"]))
    conn.commit()
    rep = hosts.run_and_log(conn, now)
    assert rep["days"] == ["2026-12-15", "2026-12-21"]
    rows = {r[0]: dict(zip(rep["columns"], r)) for r in rep["hosts"]}
    a, b = rows["HostA"], rows["HostB"]
    assert (a["new"], a["gone"], a["resold"], a["moved_in"], a["moved_out"]) == (1, 2, 0, 1, 0)
    assert (b["new"], b["gone"], b["resold"], b["renamed"], b["moved_out"]) == (0, 0, 2, 1, 1)   # renamed: Sunrise
    assert rep["switched"] == [["HostB", "HostA", 1]] and rep["total"][4] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT server_id, kind, evidence, gap_days FROM server_handovers")
        got = {r[0]: r[1:] for r in cur.fetchall()}
        assert got[ids["resold"]] == ("resold", ["map", "mods", "gap"], 3)
        assert got[ids["default"]] == ("resold", ["slots", "default_name"], 1)
        assert got[ids["renamed"]][0] == "renamed" and ids["rebrand"] not in got
        cur.execute("SELECT gone FROM host_daily WHERE host = 'HostA' AND date = '2026-12-22'")
        assert cur.fetchone()[0] is None                       # too early to say
        cur.execute("SELECT name FROM server_tenants WHERE server_id = %s", (ids["resold"],))
        assert cur.fetchone()[0] == "Kittens Paradise"
    assert hosts.run_and_log(conn, now + dt.timedelta(hours=2)) == rep     # once a day
    from launcherdb import config                                          # ARK: rentals with a password
    with conn.cursor() as cur:
        cur.execute("UPDATE server_snapshots SET password = true WHERE server_id = ANY(%s) AND date = '2026-12-16'",
                    ([ids["new"], ids["gone"]],))
        for asa in (True, False):
            monkeypatch.setattr(config, "IS_ASA", asa)
            hosts.count(conn, today)
            cur.execute("SELECT sum(new), sum(gone) FROM host_daily WHERE host = 'HostA' AND date >= '2026-12-15'")
            assert cur.fetchone() == ((0, 1) if asa else (1, 2))
    monkeypatch.setattr(hosts, "VERSION", "x")                             # a new rule starts again: same result
    again = hosts.run_and_log(conn, now)
    assert again["total"] == rep["total"] and again["hosts"] == rep["hosts"]
    nxt = hosts.run_and_log(conn, now + dt.timedelta(days=1))              # the next day starts where it stopped
    assert nxt["days"] == ["2026-12-16", "2026-12-22"] and nxt["total"][6] == rep["total"][6]


def test_update_versions(monkeypatch):
    from launcherdb import config, updates as u
    assert u.key("42.22") == u.key("42.22.0") < u.key("42.23.0") and u.key("42.23.0-RC4") is None
    assert u.key("01.03.40") < u.key("01.03.50") and u.key("") is None and u.key("104.9") < u.key("104.13")
    monkeypatch.setattr(config, "IS_PZ", True)
    assert u.key("1.0.0.0") is None
    d = [dt.date(2026, 12, i) for i in range(1, 6)]
    found = u.find([(d[0], {(1,): 900, (9, 9): 2}), (d[1], {(1,): 890, (2,): 10}), (d[2], {(1,): 840, (2,): 60}),
                    (d[3], {(2,): 990, (3,): 4}), (d[4], {(1,): 300, (2,): 700})])
    assert found == [{"key": (2,), "start": d[2], "replaced": (1,), "from_start": False}]


def test_game_updates(conn):
    import json

    from launcherdb import current, db, updates
    from launcherdb.db import _store_list
    today = dt.date(2026, 12, 24)
    at = dt.datetime.combine(today, dt.time(1), dt.timezone.utc)
    start = dt.date(2026, 12, 18)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO ip_info (ip, provider, provider_kind, looked_up_at) VALUES ('10.95.0.1', 'HostA', 'game_host', now())")
        for i in range(40):     # 30 move on day 0 or 1, 6 stay behind, 4 go silent; the last 10 never have players
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, trust_score, version)
                           VALUES ('dayz', '10.95.0.1', %s, now(), now(), 90, %s) RETURNING id""",
                        (i + 1, "1.2" if i < 30 else "1.1"))
            sid = cur.fetchone()[0]
            for n in range(16):
                day = dt.date(2026, 12, 8) + dt.timedelta(days=n)
                if i >= 36 and day >= start:
                    continue
                new = i < 30 and day >= start + dt.timedelta(days=i % 2)
                cur.execute("""INSERT INTO server_snapshots (server_id, date, version, players_peak, players_sum, checks, answered_checks)
                               VALUES (%s, %s, %s, 5, %s, 12, 12)""", (sid, day, "1.2" if new else "1.1", 0 if 20 <= i < 30 else 60))
            _store_list(cur, sid, start - dt.timedelta(days=1), [11, 12, 14] + ([13] if i < 30 else [15] if i < 35 else []), None, "a2s")
            if i < 36:
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, 5, 5, true)""", (sid, at))
        for mod, name, days in ((11, "CF", (-2, -14)), (12, "Trader", (1,)), (13, "Maps", (4, -18)), (14, "Never", ()), (15, "Rare", (0,))):
            cur.execute("INSERT INTO mods (workshop_id, title) VALUES (%s, %s)", (mod, name))
            for n in days:
                cur.execute("INSERT INTO mod_updates (mod_id, updated_at) VALUES (%s, %s)",
                            (mod, dt.datetime(2026, 12, 18, 9, tzinfo=dt.timezone.utc) + dt.timedelta(days=n)))
        for n in range(16):
            day = dt.datetime(2026, 12, 8, 12, tzinfo=dt.timezone.utc) + dt.timedelta(days=n)
            cur.execute("""INSERT INTO check_totals VALUES (%s, 'community', 'all', '', 40, 40, 30, %s, 0, 0, 0, 0)""",
                        (day, 90 if day.date() >= start else 100))
        for h, new in ((0, 0), (2, 6), (4, 20), (6, 33)):     # checks: first seen at +2 h
            for version, servers in (("1.1", 36 - new), ("1.2", new)):
                if servers:
                    cur.execute("INSERT INTO version_checks VALUES (%s, %s, %s, 1, 1)",
                                (dt.datetime(2026, 12, 18, 6, tzinfo=dt.timezone.utc) + dt.timedelta(hours=h), version, servers))
    conn.commit()
    current.refresh(conn, at)
    rep = updates.run_and_log(conn, at)
    assert rep is not None and len(rep["updates"]) == 1
    up = rep["updates"][0]
    assert (up["version"], up["replaced"], up["start"], up["active_servers"]) == ("1.2", "1.1", "2026-12-18", 30)
    assert up["steps"]["day0"]["new"] == 33.3 and up["steps"]["day1"] == {
        "new": 66.7, "older": 20.0, "silent": 13.3, "silent_usual": 0.0}
    assert "day7" not in up["steps"] and up["hosts_day1"] == [["HostA", 30, 66.7, 13.3]]
    assert up["players"] == {"days": 3, "after": 90, "week_before": 100, "change_pct": -10.0}
    assert up["hours"] == {"first_seen": "2026-12-18T08:00+00:00", "to_50pct": 2.0, "to_80pct": 4.0, "to_90pct": 4.0}
    assert updates._now(conn)[0][:2] == ["1.2", 30]
    m = up["mods"]      # CF updated two days before, Trader on day 1, Maps on day 4, Rare isn't on enough servers
    assert m["in_use"] == 4 and m["updated_pct"] == {"day0": 0.0, "day1": 25.0, "day3": 25.0}
    assert m["usual_pct"] == {"day0": 6.2, "day1": 6.2, "day3": 12.5}
    assert m["quick"] == [["12", "Trader", 40, 1]] and m["later"] == [["13", "Maps", 30, 4]]
    live = json.loads(db.meta_get(conn, "updates_live"))
    assert live["progress"]["version"] == "1.2" and live["progress"]["points"][0][0] == 0.0
    assert [p[1] for p in live["progress"]["points"]][:3] == [16.7, 55.6, 91.7]
    pub = updates.public(rep, live["now"], live["progress"])
    assert "HostA" not in json.dumps(pub) and pub["updates"][0]["steps"] == up["steps"] and pub["versions_now"][0][0] == "1.2"
    assert updates.public(None) is None and updates.progress(None, []) is None
    assert updates.run_and_log(conn, at + dt.timedelta(hours=2))["seconds"] == rep["seconds"]    # not worked out again


def _wipe_server(cur, port, first, game="rust", tags=None):
    cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, trust_score, tags)
                   VALUES (%s, '10.96.0.1', %s, %s, now(), 90, %s) RETURNING id""", (game, port, first, tags))
    return cur.fetchone()[0]


def test_wipe_results(conn, monkeypatch):
    from launcherdb import config, wipes
    monkeypatch.setattr(config, "IS_RUST", True)
    monkeypatch.setattr(wipes, "MIN_GROUP", 1)
    monkeypatch.setattr(wipes, "MIN_VALUES", 1)
    utc = dt.timezone.utc
    start, now = dt.datetime(2026, 12, 9, tzinfo=utc), dt.datetime(2026, 12, 24, 1, tzinfo=utc)
    wipe = dt.datetime(2026, 12, 14, 19, tzinfo=utc)             # a Monday
    with conn.cursor() as cur:
        a, b, c = (_wipe_server(cur, p, start, tags=["weekly"]) for p in (1, 2, 3))
        t = start
        while t < now:
            # a: 10 before, 40 on day 1, 20 after. The game as a whole doubles from the wipe on.
            on = 10 if t < wipe else 40 if t < wipe + dt.timedelta(days=1) else 20
            for sid, n in ((a, on), (b, 10), (c, 1)):
                cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, online)
                               VALUES (%s, %s, %s, %s, true)""", (sid, t, n, n))
            cur.execute("INSERT INTO check_totals VALUES (%s, 'community', 'all', '', 3, 3, 3, %s, 0, 0, 0, 0)",
                        (t, 1000 if t < wipe else 2000))
            t += dt.timedelta(hours=2)

        def known(sid, at, exact=True, source="born", seen=None):
            cur.execute("INSERT INTO server_wipes VALUES (%s, %s, %s, %s, %s, %s)",
                        (sid, at.date(), source, seen or at, now, at if exact else None))
        known(a, wipe)
        known(a, dt.datetime(2026, 12, 7, 19, tzinfo=utc), exact=False, seen=start)      # before we started: no time
        known(b, dt.datetime(2026, 12, 15, 12, tzinfo=utc), exact=False, seen=dt.datetime(2026, 12, 15, 14, tzinfo=utc))
        known(b, dt.datetime(2026, 12, 17, 13, tzinfo=utc))                                # 2 days on: spoils both
        known(c, wipe, source="dated")                                                   # from a name: left out
    conn.commit()
    rep = wipes.run_and_log(conn, now)
    assert rep is not None and rep["timed"] == 3 and rep["used"] == 2
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM wipe_results WHERE server_id = %s", (a,))
        r = dict(zip([d.name for d in cur.description], cur.fetchone()))
        assert (r["how"], r["days_since_last"], r["before_avg"], r["day1_peak"], r["day1_avg"], r["day3_avg"],
                r["day7_avg"]) == ("exact", 7.3, 10, 40, 40, 20, 20)
        assert r["day1_share"] / r["before_share"] == 2                                   # 4x players, 2x share
        cur.execute("""SELECT wiped_at, how, before_avg IS NULL, day1_avg, day3_avg FROM wipe_results
                       WHERE server_id = %s ORDER BY 1""", (b,))
        first, second = cur.fetchall()
        assert first[0] == dt.datetime(2026, 12, 15, 13, tzinfo=utc) and first[1:] == ("check", False, 10, None)
        assert second[1:] == ("exact", True, 10, 10)
    mon = dict((x[0], x) for x in rep["weekday"])["Mon"]
    assert mon[1:8] == [1, 1, 10, 40, 4, 2, 100] and mon[9:] == [0.5, 0.5]
    assert rep["cadence"][0][:3] == ["weekly", 2, 2]
    assert wipes.run_and_log(conn, now + dt.timedelta(hours=2))["seconds"] == rep["seconds"]


def test_wipe_report_counts_owners_once():
    from launcherdb import wipes
    assert wipes.owner(1, "X", "discord.gg/A", "https://www.big.gg/shop") == "big.gg"
    assert wipes.owner(1, "X", "discord.gg/A", "https://steamcommunity.com/groups/x") == "discord.gg/a"
    assert wipes.owner(1, "Rearmed EU4", None, None) == "name:rearmed" and wipes.owner(1, "EU 2x", None, None) == "id:1"

    def row(own, share):
        return {"owner": own, "before_avg": 10, "day1_avg": 10 * share, "before_share": 1, "day1_share": share,
                "day3_share": None, "day7_share": None}
    rows = [row("network", 10)] * 30 + [row(f"o{i}", 2) for i in range(11)]
    assert wipes._line("Mon", rows) == ["Mon", 12, 41, 10, 20, 2, 2, 100, 0, None, None]


def test_wipes_from_day_reset(conn, monkeypatch):
    import json
    from launcherdb import config, wipes
    monkeypatch.setattr(config, "IS_SDTD", True)
    now = dt.datetime(2026, 12, 25, 12, tzinfo=dt.timezone.utc)
    before = now - dt.timedelta(hours=2)
    with conn.cursor() as cur:
        ids = [_wipe_server(cur, 10 + i, before, "7dtd") for i in range(5)]

        def show(days, at):
            for sid, d in zip(ids, days):
                cur.execute("UPDATE servers SET list_info = %s, last_seen = %s WHERE id = %s", (json.dumps({"day": d}), at, sid))
                cur.execute("INSERT INTO player_checks (server_id, checked_at, online) VALUES (%s, %s, true)", (sid, at))
        show((50, 3, 500, 40, None), before)
        assert wipes.detect(conn, before) == 0
        show((2, 1, 200, 41, 5), now)       # wiped / too early to tell / an old save put back / going on / new
        assert wipes.detect(conn, now) == 1
        cur.execute("SELECT server_id, source, wiped_at FROM server_wipes")
        assert cur.fetchall() == [(ids[0], "reset", now - dt.timedelta(hours=1))]
        cur.execute("SELECT day FROM server_days ORDER BY server_id")
        assert [r[0] for r in cur.fetchall()] == [2, 1, 200, 41, 5]


def test_wipe_time_is_kept(conn):
    from launcherdb import db, names
    now = dt.datetime(2026, 12, 25, 12, tzinfo=dt.timezone.utc)
    born = dt.datetime(2026, 12, 24, 19, 5, tzinfo=dt.timezone.utc)
    with conn.cursor() as cur:
        for source, at in (("dated", None), ("born", born), ("dated", None)):
            sid = db.upsert_server(cur, "rust", "10.97.0.1", 1, None, None, "X", "m", "1", now, True, wiped_at=at,
                                   name_info=names.NameInfo(wipe_date=born.date(), wipe_source=source))
        cur.execute("SELECT source, wiped_at FROM server_wipes WHERE server_id = %s", (sid,))
        assert cur.fetchall() == [("born", born)]


def test_idle_players_count_at_steams_figure(conn, monkeypatch):
    from launcherdb import analysis, config, suspect_counts
    monkeypatch.setattr(config, "IS_RUST", True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    day = 86400
    ids = {}

    def checks(cur, name, own, steam, median, n=10, start=1):
        for h in range(start, start + n):
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players, max_players, online,
                                                      list_count, list_median, list_verdict)
                           VALUES (%s, %s, %s, %s, 200, true, %s, %s, 'confirmed')
                           ON CONFLICT (server_id, checked_at) DO UPDATE SET steam_players = EXCLUDED.steam_players""",
                        (ids[name], now - dt.timedelta(hours=h), steam, own, own, median))
    with conn.cursor() as cur:
        for i, (name, own, steam, median, n) in enumerate((
                ("idle", 100, 10, 2 * day, 10), ("facepunch", 100, 10, 2 * day, 10), ("quick faces", 100, 10, 3600, 10),
                ("steam agrees", 100, 95, 2 * day, 10), ("too few checks", 100, 10, 2 * day, 4))):
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, last_answered, current_name, is_official)
                           VALUES ('dayz', '10.98.0.1', %s, %s, %s, %s, %s, %s) RETURNING id""",
                        (i + 1, now - dt.timedelta(days=9), now, now, name, name == "facepunch"))
            ids[name] = cur.fetchone()[0]
            checks(cur, name, own, steam, median, n)
    conn.commit()

    def trust():
        analysis.run(conn, now)
        with conn.cursor() as cur:
            cur.execute("SELECT trust_score, trust_reasons::text FROM servers WHERE id = %s", (ids["idle"],))
            return cur.fetchone()
    before = trust()
    r = suspect_counts.apply(conn, now)
    assert (r["counted_at_steam"], r["newly_marked"], r["checks_recounted"]) == (1, 1, 10)
    with conn.cursor() as cur:
        assert suspect_counts.flagged(cur) == {ids["idle"]}
        cur.execute("SELECT DISTINCT list_verdict FROM player_checks WHERE server_id = %s", (ids["idle"],))
        assert cur.fetchall() == [("inflated",)]
    assert trust() == before and "inflated" not in before[1]          # same score, still visible

    with conn.cursor() as cur:            # a little over the line: kept, so it doesn't flip back and forth
        cur.execute("UPDATE player_checks SET steam_players = 35 WHERE server_id = ANY(%s)", ([ids["idle"], ids["too few checks"]],))
    assert suspect_counts.apply(conn, now)["unmarked"] == 0
    with conn.cursor() as cur:            # clearly past it: counts normally again
        cur.execute("UPDATE player_checks SET steam_players = 60 WHERE server_id = %s", (ids["idle"],))
    assert suspect_counts.apply(conn, now)["unmarked"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT inflated_count, inflated_why FROM servers WHERE id = %s", (ids["idle"],))
        assert cur.fetchone() == (False, None)


def test_lists_against_uptime(conn, monkeypatch):
    from launcherdb import a2s, config, conn_times, rust_details as rd, steam
    from launcherdb.playerlist import ListSummary
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "IS_RUST", True)
    now = dt.datetime(2026, 12, 26, 12, tzinfo=dt.timezone.utc)

    def players(hours, n=20):
        return ListSummary.of([a2s.Player("", 0, hours * 3600 + i) for i in range(n)])
    assert rd.over_uptime(players(50), 10 * 3600) == (20, 20) and rd.over_uptime(players(9), 10 * 3600) == (20, 0)
    assert rd.over_uptime(players(10.4), 10 * 3600) == (20, 0)             # within the 15-minute steps
    assert rd.over_uptime(players(50, 9), 3600) is None and rd.over_uptime(players(50), None) is None
    assert rd.over_uptime(None, 3600) is None

    # a: just restarted, players "connected" for 53 h, Steam sees few. b: up for days, the same people idling.
    # c: ordinary
    for h in range(8):
        at = now - dt.timedelta(hours=2 * h)
        results = []
        for ip, steam_n, hours, up in (("10.99.0.1", 3, 53, 5), ("10.99.0.2", 3, 53, 100), ("10.99.0.3", 20, 2, 30)):
            s = steam.ListedServer(ip, 28015, 28015, "1", "Rusty", "Procedural Map", "1", steam_n, 60, "")
            i = a2s.ServerInfo("Rusty", "Procedural Map", "rust", "Rust", 0, 20, 60, 0, "d", "l", False, True, "1", game_port=28015)
            results.append(Result(s, info=i, plist=players(hours), details=rd.parse({"fps": "60", "uptime": str(up * 3600)})))
        _write_results(conn, results, at, with_mods=False)
        assert rd.store(conn, results, at) is not None
    with conn.cursor() as cur:
        up = conn_times.report(cur, now)["uptime"]
        assert up["groups"]["suspect"] == {"compared": 2, "mostly_impossible": 1, "players_on_those": 20, "impossible_share": 0.5}
        assert up["groups"]["normal"]["mostly_impossible"] == 0 and up["groups"]["normal"]["impossible_share"] == 0
        assert up["servers"] == [["10.99.0.1:28015", 20, 3, 53.0, 5.0, 1.0, 8, False]] and up["marked"] == []
        # measured only: the comparison itself changes nothing
        assert {r["address"] for r in conn_times.idle(cur, now)} == {"10.99.0.1:28015", "10.99.0.2:28015"}
        cur.execute("SELECT count(*) FROM servers WHERE inflated_count")
        assert cur.fetchone()[0] == 0


def test_next_wipe_rule():
    from launcherdb import wipe_next as w
    T = lambda m, d, h=19, y=2026: dt.datetime(y, m, d, h, tzinfo=dt.timezone.utc)     # noqa: E731
    assert w.forced(2026, 12) == T(12, 3) and w.forced(2027, 1) == T(1, 7, 19, 2027)
    assert w.forced(2026, 7) == T(7, 2, 18) and w.forced(2026, 1) == T(1, 1)            # 19:00 in the UK; a month starting on it
    force = T(1, 7, 19, 2027)
    now = T(12, 28, 12)
    p = lambda wipes, cycle=None, at=now: w.predict(wipes, cycle, at)                   # noqa: E731
    assert p([]) is None
    assert p([T(12, 14, 15), T(12, 21, 15)]) == (T(12, 28, 15), "history")              # weekly by itself, no tag
    assert p([T(12, 3), T(12, 7, 15), T(12, 14, 15), T(12, 21, 17)]) == (T(12, 28, 17), "history")   # the forced wipe is no rhythm
    assert p([T(12, 10), T(12, 24)]) == (force, "forced_wipe")                            # every 2 weeks lands on the forced wipe
    assert p([T(12, 14), T(12, 17), T(12, 21), T(12, 24)]) == (T(12, 28), "history")     # twice a week
    assert p([T(12, 13), T(12, 16), T(12, 19), T(12, 22), T(12, 25)])[0] == T(12, 28)   # every 3 days
    assert p([T(12, 24, 15)], "weekly") == (T(12, 31, 15), "schedule")
    assert p([T(12, 18)], "biweekly") == (T(1, 1, 19, 2027), "schedule")
    assert p([T(12, 27)], "biweekly") == (force, "latest")                                # would be after the forced wipe
    assert p([T(12, 3, 20)], "monthly") == p([T(12, 9)]) == (force, "latest")
    assert p([T(12, 4, 20)], "weekly") == (force, "latest")                               # it skipped its week
    assert p([T(12, 21, 11)], "weekly") is None                                           # due an hour ago: wait and see
    assert p([T(11, 20)], "weekly") is None and p([T(10, 1)]) is None                     # not wiped at the last forced wipe
    assert p([T(12, 21, 15), T(12, 21, 18)], "weekly") == (T(12, 28, 18), "schedule")    # wiped twice in a day
    # Mondays, with January's forced wipe since: Mondays go on
    assert p([T(12, 21), T(12, 28), T(1, 4, 19, 2027), T(1, 7, 20, 2027)], "weekly", T(1, 8, 12, 2027)) == (T(1, 11, 19, 2027), "history")


def test_next_wipe_run_and_backtest(conn):
    from launcherdb import current, wipe_next
    utc = dt.timezone.utc
    start, now = dt.datetime(2026, 12, 9, tzinfo=utc), dt.datetime(2026, 12, 28, 13, tzinfo=utc)
    mon = [dt.datetime(2026, 12, d, 15, tzinfo=utc) for d in (14, 21)]
    with conn.cursor() as cur:
        ids = [_wipe_server(cur, 20 + i, start, tags=t) for i, t in enumerate((["weekly"], None, ["weekly"], None))]
        for sid, wipes in zip(ids, (mon, [dt.datetime(2026, 12, 3, 20, tzinfo=utc)], [dt.datetime(2026, 12, 12, 1, tzinfo=utc)], [])):
            for at in wipes:
                cur.execute("INSERT INTO server_wipes VALUES (%s, %s, 'born', %s, %s, %s)", (sid, at.date(), at + dt.timedelta(hours=1), now, at))
            cur.execute("UPDATE servers SET wiped_at = %s, last_seen = %s WHERE id = %s", (wipes[-1] if wipes else None, now, sid))
            cur.execute("INSERT INTO player_checks (server_id, checked_at, steam_players, online) VALUES (%s, %s, 5, true)", (sid, now))
        cur.execute("UPDATE servers SET next_wipe_at = now(), next_wipe_from = 'schedule' WHERE id = %s", (ids[3],))   # out of date
    conn.commit()
    rep = wipe_next.run(conn, now)
    assert rep["estimates"] == {"history": 1, "latest": 2}
    assert rep["backtest"]["schedule"] == {"checked": 2, "within_2h_pct": 50, "within_day_pct": 50, "earlier_pct": 0,
                                           "later_pct": 0, "no_wipe_yet_pct": 50}
    current.refresh(conn, now)
    with conn.cursor() as cur:
        cur.execute("SELECT next_wipe_at, next_wipe_from FROM server_current ORDER BY server_id")
        force = dt.datetime(2027, 1, 7, 19, tzinfo=utc)
        assert cur.fetchall() == [(dt.datetime(2026, 12, 28, 15, tzinfo=utc), "history"), (force, "latest"), (force, "latest"), (None, None)]
    from launcherdb import gamehub
    r = {"tags": ["weekly"], "ip": "1.1.1.1", "game_port": 1, "query_port": 1, "server_id": 1, "name": "x", "map": "m", "players": 1,
         "max_players": 2, "version": "1", "country": "DE", "password": False, "official": False, "trust_score": 90, "wipe_date": None,
         "wiped_at": mon[1], "restart_every_min": None, "restart_at_min": None, "rtt_ms": 1, "last_populated": None, "typical_players": None,
         "discord": None, "has_settings": False, "discord_code": None, "discord_name": None, "discord_members": None, "discord_online": None,
         "discord_status": None, "queue": 0, "next_wipe_at": mon[1] + dt.timedelta(days=7), "next_wipe_from": "history"}
    x = gamehub.rust_out(r, now)["rust"]
    assert (x["nextWipe"], x["nextWipeFrom"]) == (int((mon[1] + dt.timedelta(days=7)).timestamp() * 1000), "history")
    for hidden in ("schedule", "forced_wipe"):                                             # not good enough to show
        assert gamehub.rust_out(r | {"next_wipe_from": hidden}, now)["rust"]["nextWipe"] is None
    x = gamehub.rust_out(r, now + dt.timedelta(hours=3))["rust"]
    assert x["nextWipe"] is None and x["nextWipeFrom"] is None                             # passed


def test_hosting_month(conn, tmp_path):
    from launcherdb import db, hosts_month as hm, status
    assert hm.bounds("2026-12") == (dt.date(2026, 12, 1), dt.date(2026, 12, 31)) and hm.bounds("2026-02")[1] == dt.date(2026, 2, 28)
    assert hm.before("2027-01") == "2026-12"
    with conn.cursor() as cur:
        for i in range(20):                                   # 9 to 28 December
            d = dt.date(2026, 12, 9) + dt.timedelta(days=i)
            for host, n, new in (("HostA", 100 + i, 2), ("HostB", 50, 0)) + ((("Late", 7, 7),) if i == 19 else ()):
                cur.execute("INSERT INTO host_daily VALUES (%s, %s, 'game_host', %s, %s, %s, %s, 1, 0, 0, 0, 0)",
                            (d, host, n, n // 2, new, None if i > 16 else 1))
        for port, host, players in ((1, "HostA", 30), (2, "HostA", 12), (3, "HostB", 8)):
            sid = _wipe_server(cur, port, dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc), "dayz")
            cur.execute("UPDATE servers SET ip = %s WHERE id = %s", (f"10.97.0.{port}", sid))
            cur.execute("INSERT INTO ip_info (ip, provider, provider_kind) VALUES (%s, %s, 'game_host')", (f"10.97.0.{port}", host))
            for i in range(20):
                cur.execute("INSERT INTO server_snapshots (server_id, date, players_sum, checks) VALUES (%s, %s, %s, 12)",
                            (sid, dt.date(2026, 12, 9) + dt.timedelta(days=i), players * 12))
    conn.commit()
    now = dt.datetime(2026, 12, 29, 1, tzinfo=dt.timezone.utc)
    r = hm.run_and_log(conn, now)
    assert (r["from"], r["to"], r["days"], r["gone_until"]) == ("2026-12-09", "2026-12-28", 20, "2026-12-25")
    rows = {x[0]: dict(zip(r["columns"], x)) for x in r["hosts"]}
    assert (rows["HostA"]["servers"], rows["HostA"]["start"], rows["HostA"]["players"], rows["HostA"]["new"], rows["HostA"]["gone"]) == (116, 103, 42, 40, 17)
    assert rows["Late"]["servers"] == 1 and rows["HostB"]["players"] == 8
    assert hm.run_and_log(conn, now + dt.timedelta(hours=2)) is None                       # once a day
    hm.run_and_log(conn, now + dt.timedelta(days=5))                                      # 3 January: both months, January is empty
    import json
    assert json.loads(db.meta_get(conn, "hosts_month:2026-12"))["computed"] == "2027-01-03" and not db.meta_get(conn, "hosts_month:2027-01")
    text = hm.markdown({"dayz": r}, "2026-12")
    asa = hm.markdown({"asa": r, "dayz": r}, "2026-12")
    assert "| HostA | 116 | " in asa.split("## ")[1] and "Nitrado" in asa                   # ARK isn't added up with the rest
    assert "# Game server hosting, December 2026" in text and "| HostA | 116 | 69% |" in text and "+13%" in text and "IPinfo" in text
    assert "No figures" in hm.markdown({}, "2026-11")
    assert r["window"] == 7 and hm.report(conn, "2026-12", dt.date(2026, 12, 18))["window"] == 4            # 9 days: no overlap
    # what the backup service writes
    assert status.backup_state(str(tmp_path)) is None
    (tmp_path / "last-backup.txt").write_text("2026-12-28T03:30Z ok launcherdb-x.sql.gz 116 MB\n")
    (tmp_path / "offsite-last.txt").write_text("2026-12-28T03:31Z FAILED launcherdb-x.sql.gz: token ok expired\n")
    assert status.backup_state(str(tmp_path)) == {"at": "2026-12-28T03:30Z", "ok": True, "offsite_ok": False}


def test_a_maps_own_mod():
    from launcherdb.new_maps import map_mod
    titles = {1: "CF", 2: "Krasna Map", 3: "Trader", 4: "Assets"}
    assert map_mod("Krasna", 10, {1: 10, 2: 9, 3: 8}, {1: 900, 2: 9, 3: 8}, titles) == 2          # by name
    assert map_mod("Hidden Isle", 10, {1: 10, 4: 9, 3: 5}, {1: 900, 4: 10, 3: 5}, titles) == 4   # hardly used elsewhere
    assert map_mod("Hidden Isle", 1, {1: 1, 4: 1}, {1: 900, 4: 1}, titles) is None               # one server: could be anything
    assert map_mod("Chernarus", 10, {1: 9}, {1: 900}, titles) is None
    assert map_mod("K", 0, {}, {}, titles) is None


def test_new_map_launch(conn, caplog):
    """History from 1 Dec. Krasna: a test server from the start, launch on 10 Dec with 4 servers."""
    import json as _json
    import logging

    from launcherdb import new_maps
    from launcherdb.db import _store_list
    first, launch, today = dt.date(2026, 12, 1), dt.date(2026, 12, 10), dt.date(2026, 12, 20)
    day = dt.timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO mods (workshop_id, title, created_at) VALUES (1, 'CF', '2020-01-01'),
                       (2, 'Krasna', '2026-11-01'), (3, 'Oldland Terrain', '2022-01-01'), (4, 'Secret Isle', '2026-12-01')""")

        def server(n, name, maps, mods, trust=90, players=None, seen=first, checks=12):
            """maps(day) -> map name or None (not running); players(day) -> average"""
            cur.execute("""INSERT INTO servers (game, ip, query_port, first_seen, last_seen, trust_score, current_name)
                           VALUES ('dayz', '10.97.0.1', %s, %s, %s, %s, %s) RETURNING id""", (n, seen, today, trust, name))
            sid = cur.fetchone()[0]
            for i in range((today - first).days + 1):
                d = first + i * day
                if d < seen or not (m := maps(d)):
                    continue
                cur.execute("""INSERT INTO server_snapshots (server_id, date, map_name, max_players, players_peak, players_sum,
                                                             checks, answered_checks, queue_peak)
                               VALUES (%s, %s, %s, 60, %s, %s, %s, %s, 2)""",
                            (sid, d, m, players(d), players(d) * checks, checks, checks))
            _store_list(cur, sid, today - day, mods, None, "a2s")
            return sid

        old = lambda d: d < launch      # noqa: E731
        server(1, "Karma Test", lambda d: "Krasna", [1, 2], players=lambda d: 30 if d >= launch else 20 if d == launch - day else 0)     # busy the evening before
        server(2, "Karma Krasna 2", lambda d: "Krasna", [1, 2], players=lambda d: 45, seen=launch)
        server(3, "Karma Krasna 3", lambda d: "Livonia" if old(d) else "Krasna", [1, 2], players=lambda d: 20 if old(d) else 15)
        server(4, "Zebra Krasna", lambda d: "Chernarus" if old(d) else "Krasna", [1, 2], players=lambda d: 10)
        server(5, "Karma Cherno", lambda d: "Chernarus", [1], players=lambda d: 40 if old(d) else 20)       # the sibling that lost
        server(6, "Somebody Else", lambda d: "Chernarus", [1], players=lambda d: 60)
        server(7, "Fake Krasna", lambda d: "Krasna", [1, 2], trust=10, players=lambda d: 60)               # not trusted: not counted
        for n in (8, 9, 10):        # an old map somebody brings back, first seen in our history on the 12th
            server(n, f"Retro{n} land", lambda d: "Oldland", [1, 3], players=lambda d: 20, seen=dt.date(2026, 12, 12))
        for n in (13, 14, 15):      # three servers nobody can tell the map mod of
            server(n, f"Metro{n} club", lambda d: "Mystery", [1], players=lambda d: 10, seen=dt.date(2026, 12, 13))
        for n in range(20, 65):     # "zebra" is a common word: not one community
            server(n, f"Zebra {n}", lambda d: "Chernarus", [1], players=lambda d: 0)
        for n in range(70, 115):    # as many for "karma", but most of the map's players are theirs
            server(n, f"Karma {n}", lambda d: "Chernarus", [1], players=lambda d: 0)
        server(11, "Quiet tester", lambda d: "Secret Isle", [1, 4], players=lambda d: 1, seen=dt.date(2026, 12, 15))
        server(12, "Late one", lambda d: "Livonia", [1], players=lambda d: 50, checks=6)    # on the list half the day
        for h, n in ((10, 80), (18, 130)):
            cur.execute("INSERT INTO check_totals VALUES (%s, 'community', 'map', 'Krasna', 4, 4, 4, %s, 0, 0, 0, 0)",
                        (dt.datetime(2026, 12, 10, h, tzinfo=dt.timezone.utc), n))
    conn.commit()
    now = dt.datetime.combine(today, dt.time(3), dt.timezone.utc)
    with caplog.at_level(logging.INFO):
        rep = new_maps.run_and_log(conn, now)
        new_maps.run_and_log(conn, now + dt.timedelta(hours=2))     # same day: logged again, not redone
    lines = [r.getMessage() for r in caplog.records if "LAUNCHERDB_MAPS" in r.getMessage()]
    assert len(lines) == 2 and lines[0] == lines[1] and _json.loads(lines[0].split("MAPS ")[1]) == rep

    assert (rep["history_from"], rep["until"]) == ("2026-12-01", "2026-12-19")
    k, = rep["launched"]
    assert (k["map"], k["launch"], k["first_seen"], k["first_seen_is_history_start"]) == ("Krasna", "2026-12-10", "2026-12-01", True)
    assert k["mod"] == {"id": "2", "name": "Krasna", "published": "2026-11-01"}
    assert k["days"][0] == [0, "2026-12-10", 4, 4, 100.0, 130, 42, 2] and k["days"][-1][0] == 9 and len(k["days"]) == 10
    assert k["now"] == {"servers": 4, "with_players": 4, "players": 100.0, "rank": 1, "share_pct": 33.78}
    assert k["servers_from"] == {"new_servers": 1, "switched": 2, "from_maps": [["Chernarus", 1], ["Livonia", 1]], "not_known": 1}
    assert [s[1] for s in k["top_servers"]] == ["Karma Krasna 2", "Karma Test", "Karma Krasna 3", "Zebra Krasna"]
    assert k["mods"] == [["1", "CF", 4]] and k["mod_lists"] == 4       # the map's own mod isn't repeated
    assert k["compared"] == {"before": ["2026-12-03", "2026-12-09"], "after": ["2026-12-10", "2026-12-16"]}
    lost = {r[0]: r[1:3] for r in k["other_maps"]["lost"]}
    assert [r[0] for r in k["other_maps"]["gained"]] == ["Oldland"]     # not the map somebody is still testing, nor one under 20 players
    assert lost["Chernarus"] == [110.0, 80.0] and lost["Livonia"] == [45.0, 25.0]
    s = k["siblings"]       # "karma": the Chernarus servers; the switched one ran the map itself. "zebra" has no other server
    assert (s["communities"], s["servers"], s["before"]["players"], s["after"]["players"]) == (1, 46, 40.0, 20.0)
    assert s["names"][0][0] == "name:karma" and s["names"][0][2] and ["name:zebra", 46, False] in s["names"]

    assert [(r["map"], r["launch"], r["servers"], r["players"]) for r in rep["returning"]] == [("Oldland", "2026-12-12", 3, 60.0)]
    assert [(r["map"], r["launch"], r["mod"]) for r in rep["unclear"]] == [("Mystery", "2026-12-13", None)]
    assert [(r["map"], r["first_seen"], r["servers"]) for r in rep["spotted"]] == [("Secret Isle", "2026-12-15", 1)]
    pub = new_maps.public(rep)
    assert [m["map"] for m in pub["maps"]] == ["Krasna"] and "siblings" not in _json.dumps(pub) and "Secret" not in _json.dumps(pub)
    assert new_maps.report(conn, first) == {"launched": [], "returning": [], "unclear": [], "spotted": []}
