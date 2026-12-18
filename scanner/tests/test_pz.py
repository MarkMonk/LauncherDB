import asyncio
import datetime as dt

from launcherdb import a2s, config, pz, steam


def test_listings_left_out_and_build():
    assert pz.keep_listing(";modded;pvp;VERSION:42.23.0")
    assert not pz.keep_listing("hidden;modded;pvp;VERSION:42.23.0")
    assert not pz.keep_listing("hidden;hosted;vanilla;VERSION:42.23.0")
    assert not pz.keep_listing(";hosted;vanilla;VERSION:42.22")
    assert pz.build_of(";modded;closed;VERSION:42.23.0-RC4") == "42.23.0-RC4"
    assert pz.build_of(";modded;pvp") is None and pz.build_of("VERSION:junk!") is None


def test_rules_are_joined_and_cleaned():
    raw = [(b"modCount", b"3"), (b"open", b"0"), (b"public", b"1"), (b"pvp", b"0"), (b"version", b"42.23.0"),
           (b"lastWipe", b"1796781212"), (b"mods", b""),
           (b"mods:1/1", b"TchernoLib;ElyonLib;NeatUI_Framework"),
           (b"description:2/2", b"<LINE> Join discord.gg/zomb1e <RGB:1,1,1>now"),
           (b"description:1/2", b"<SIZE:large><RGB:1,0.8,0.8>Knox  Survivors")]
    st = pz.decode(raw)
    assert st["mods"] == "TchernoLib;ElyonLib;NeatUI_Framework"
    assert st["description"] == "Knox Survivors\nJoin discord.gg/zomb1e now"
    t = pz.parse(st, ";modded;closed;VERSION:42.23.0", "Knox Survivors | PvE")
    assert t.tags == ["build:42.23.0", "b42", "pve", "modded", "whitelist"]
    assert t.mod_names == ["TchernoLib", "ElyonLib", "NeatUI_Framework"] and t.mod_count == 3
    assert t.born == dt.datetime.fromtimestamp(1796781212, dt.timezone.utc)
    assert t.discord and "zomb1e" in t.discord and t.official is False
    # a light check (keywords only) gives the same tags
    assert pz.parse(None, ";modded;closed;VERSION:42.23.0", "x").tags == t.tags
    # rules only (no keywords): flags come from the rules
    t2 = pz.parse({"pvp": "1", "open": "1", "modCount": "0", "version": "41.78.16"}, None, "x")
    assert t2.tags == ["build:41.78.16", "b41", "pvp", "vanilla"]


def test_listing_keeps_public_dedicated_only(monkeypatch):
    from launcherdb import scan
    monkeypatch.setattr(config, "IS_PZ", True)
    rows = [steam.ListedServer("1.1.1.1", 16261, 16261, None, "Public PvE", "muldraugh, ky", "1.0.0.0", 12, 32,
                               ";modded;VERSION:42.23.0"),
            steam.ListedServer("2.2.2.2", 16261, 16261, None, "Friends", "muldraugh, ky", "1.0.0.0", 2, 4,
                               "hidden;hosted;vanilla;VERSION:42.23.0")]

    async def fake_list(client):
        return rows
    monkeypatch.setattr(scan.steam, "get_server_list", fake_list)
    listed_all, real, farm_map, results, samples, n_excluded = asyncio.run(scan._list_servers(None))
    assert [s.name for s in listed_all] == ["Public PvE"] and listed_all[0].version == "42.23.0"
    assert [r.listed.name for r in results] == ["Public PvE"]


def test_query_takes_build_and_rules(monkeypatch):
    from launcherdb import scan
    monkeypatch.setattr(config, "IS_PZ", True)
    monkeypatch.setattr(config, "WANTS_SETTINGS", True)

    async def info(host, port, timeout):
        return a2s.ServerInfo("Public PvE", "muldraugh, ky", "zomboid", "Project Zomboid", 108600, 12, 32, 0,
                              "d", "l", False, True, "1.0.0.0", game_port=16261, keywords=";modded;VERSION:42.23.0")

    async def rules(host, port, timeout):
        return [(b"modCount", b"1"), (b"mods:1/1", b"TchernoLib")]
    monkeypatch.setattr(scan.a2s, "query_info", info)
    monkeypatch.setattr(scan.a2s, "query_rules", rules)
    res = scan.Result(steam.ListedServer("1.1.1.1", 16261, 16261, None, "Public PvE", "muldraugh, ky", "42.23.0",
                                         12, 32, ";modded;VERSION:42.23.0"))
    asyncio.run(scan._query_server(res, want_rules=True))
    assert res.info.version == "42.23.0" and res.settings == {"modCount": "1", "mods": "TchernoLib"}
    assert res.mods is None
