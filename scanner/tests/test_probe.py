import asyncio

from launcherdb import a2s, probe, steam


def _listed(ip, port, players, version="42.13.1", tags="pvp,mods"):
    return steam.ListedServer(ip, port, 16261, None, f"Server {ip}", "Muldraugh, KY", version, players, 32, tags)


def _info(players, version="42.13.1", keywords="pvp"):
    return a2s.ServerInfo("x", "Muldraugh, KY", "zomboid", "Project Zomboid", 108600, players, 32, 0, "d", "l",
                          False, True, version, game_port=16261, keywords=keywords)


def test_summary_counts_and_spots_mod_lists():
    listed = [_listed("1.1.1.1", 16261, 25), _listed("1.1.1.1", 16263, 0), _listed("2.2.2.2", 16261, 3, "41.78.16")]
    answers = [
        (listed[0], _info(25), [(b"Mods", b"Hydrocraft;Brita"), (b"WorkshopItems", b"2392709985;2169435993"),
                                (b"PVP", b"true")]),
        (listed[1], _info(0), "TimeoutError"),
        (listed[2], None, "TimeoutError"),
    ]
    rep = probe.summarise(listed, answers)
    sl = rep["steam_list"]
    assert sl["servers"] == 3 and sl["ips"] == 2 and sl["with_players"] == 2 and sl["players"] == 28
    assert sl["players_buckets"] == {"20-49": 1, "0": 1, "1-4": 1}
    assert sl["ips_with_10plus"] == 0 and sl["named_official"] == 0
    official = steam.ListedServer("3.3.3.3", 27015, 7777, None, "Official Server #1234 - PvP", "Exiled Lands",
                                  "3.0.1", 12, 40, "")
    sl2 = probe.summarise(listed + [official], [])["steam_list"]
    assert sl2["named_official"] == 1 and sl2["named_official_players"] == 12
    smp = rep["sample"]
    assert smp["asked"] == 3 and smp["answered"] == 2 and smp["errors"] == {"TimeoutError": 1}
    assert smp["rules_answered"] == 1 and smp["rules_errors"] == {"TimeoutError": 1}
    assert dict((k, n) for k, n in smp["mod_like_rules"]) == {"Mods": 1, "WorkshopItems": 1}
    assert ["PVP", 1, "true"] in smp["rule_keys_top"]


def test_run_samples_and_logs(monkeypatch):
    listed = [_listed(f"10.0.0.{i}", 16261, i % 3) for i in range(40)]

    async def fake_list(client, app_id, capped=None):
        assert app_id == 108600
        return listed

    async def fake_info(host, port, timeout):
        return _info(int(host.rsplit(".", 1)[1]) % 3)

    async def fake_rules(host, port, timeout):
        return [(b"WorkshopItems", b"2392709985;2169435993")]

    saved = {}
    monkeypatch.setattr(probe, "_list", fake_list)
    monkeypatch.setattr(probe.a2s, "query_info", fake_info)
    monkeypatch.setattr(probe.a2s, "query_rules", fake_rules)
    monkeypatch.setattr(probe.db, "meta_set", lambda conn, k, v: saved.__setitem__(k, v))
    rep = asyncio.run(probe.run(None, 108600, "Project Zomboid"))
    assert rep["sample"]["asked"] == 40 and rep["sample"]["answered"] == 40
    assert saved["probe_108600_done"] == "1" and '"WorkshopItems"' in saved["probe_108600"]
