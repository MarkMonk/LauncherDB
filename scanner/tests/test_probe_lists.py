from launcherdb import a2s, probe_lists


def P(name, dur):
    return a2s.Player(name, 0, dur)


def test_compare_spots_shared_names_and_frozen_times():
    servers = [(1, "1.1.1.1", 2302, 10), (2, "1.1.1.1", 2402, 5)]
    # the same 3 names on both servers at once, times not moving between rounds
    fake1 = {1: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)]),
             2: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)])}
    fake2 = {1: (100, [P("Ivan", 610), P("Petr", 1100), P("Oleg", 30)]),
             2: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)])}
    r = probe_lists.compare(servers, fake1, fake2, 90)
    assert r["names_shared_across_servers"] == [1.0, 1.0] and r["time_grew_by_gap"] == 0.0
    assert r["claimed"] == 200 and r["steam"] == 15 and r["time_went_back"] > 0
    real1 = {1: (3, [P("a", 600), P("b", 60), P("c", 3000)]), 2: (2, [P("d", 100), P("e", 50)])}
    real2 = {1: (3, [P("a", 690), P("b", 150), P("c", 3090)]), 2: (2, [P("d", 190), P("f", 5)])}
    r = probe_lists.compare(servers, real1, real2, 90)
    assert r["names_shared_across_servers"] == [0.0, 0.0] and r["time_grew_by_gap"] == 1.0
    assert r["turnover_in_gap"] == 0.25 and r["median_time_change_s"] == 90


def test_blank_names_are_compared_by_time():
    t = [600.0, 60.0, 3000.0]
    assert probe_lists.times_matching(t, [x + 90 for x in t] + [5.0], 90) == 3
    assert probe_lists.times_matching(t, t, 90) == 0 and probe_lists.times_matching(t, t, 0) == 3
    r = probe_lists.compare([(1, "1.1.1.1", 1, 3)], {1: (3, [P("", x) for x in t])},
                            {1: (3, [P("", x + 90) for x in t])}, 90)
    assert r["any_time_advanced"] == 1.0 and r["any_time_frozen"] == 0.0 and r["named"] == 0


def test_conan_probe(monkeypatch):
    import asyncio
    import json

    import httpx

    from launcherdb import a2s, probe_conan, steam
    row = {"addr": "1.2.3.4:27015", "gameport": 7777, "appid": 3613780, "gamedir": "", "product": "", "name": "A",
           "players": 5, "max_players": 40, "map": "ConanSandbox", "version": "1"}
    other = row | {"addr": "1.2.3.4:27016", "appid": 730, "map": "de_dust2"}

    async def get_list(client, f):
        if "443030" in f:
            req = httpx.Request("GET", "https://x/?key=SECRET")
            raise httpx.HTTPStatusError("bad https://x/?key=SECRET", request=req, response=httpx.Response(403, request=req))
        return [row, other] if "gameaddr" in f else [row] if "3613780" in f else []

    async def info(ip, port, timeout=2.5):
        return a2s.ServerInfo("A", "ConanSandbox", "", "Conan Exiles", 9300, 5, 40, 0, "d", "l", False, False, "1",
                              game_id=3613780)

    async def rules(ip, port, timeout=2.5):
        return [(b"MOD0", b"123")]

    async def nosleep(_):
        return None
    monkeypatch.setattr(steam, "_get_list", get_list)
    monkeypatch.setattr(a2s, "query_info", info)
    monkeypatch.setattr(a2s, "query_rules", rules)
    monkeypatch.setattr(probe_conan.asyncio, "sleep", nosleep)
    r = asyncio.run(probe_conan.run())
    assert r["filters"]["app 443030"] == "HTTP 403" and "SECRET" not in json.dumps(r)
    assert r["filters"]["app 3613780"]["servers"] == 1 and r["conan_total"]["servers"] == 1   # CS server left out
    assert r["sample"]["answered"] == 1 and r["sample"]["game_ids"] == [[3613780, 1]]
