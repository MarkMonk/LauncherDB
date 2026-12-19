import asyncio

from launcherdb import asa


def _d(ip="1.2.3.4", port=7777, name="EU-PVE-TheIsland6600", players=12, maxp=70, mapn="TheIsland_WP", pve=1,
       pw=0, plat="PC+XSX+WINGDK+PS5", mods="", official="1", cluster="c1", day="63"):
    return {"Name": name, "IP": ip, "Port": port, "NumPlayers": players, "MaxPlayers": maxp, "MapName": mapn,
            "SessionIsPve": pve, "HasPassword": pw, "Battleye": 1, "PlatformType": plat, "BuildId": 103,
            "MinorBuildId": 5, "ClusterId": cluster, "DayTime": day, "ModIDs": mods, "IsOfficial": official}


def test_entries_and_keep():
    e = asa.entry_of(_d(), official_list=True)
    assert (e.ip, e.port, e.players, e.max_players, e.version) == ("1.2.3.4", 7777, 12, 70, "103.5")
    assert e.official and e.pve is True and e.password is False and e.platforms == ("PC", "PS5", "WINGDK", "XSX")
    assert asa.entry_of(_d(ip="ark.example.com"), True) is None and asa.entry_of(_d(port=0), True) is None
    rental = asa.entry_of(_d(official="0", pw=1, players=0), official_list=False)
    busy_rental = asa.entry_of(_d(official="0", pw=1, players=3), official_list=False)
    public = asa.entry_of(_d(official="0", pw=0, players=0), official_list=False)
    assert not rental.official and not asa.keep(rental) and asa.keep(busy_rental) and asa.keep(public)
    assert asa.mod_ids("928793, 900062") == ["928793", "900062"] and asa.mod_ids(["1", ""]) == ["1"]


def test_maps_platforms_tags():
    assert asa.map_display("TheIsland_WP") == "The Island" and asa.map_display("ScorchedEarth_WP") == "Scorched Earth"
    assert asa.map_display("Appalachia_Official_WP") == "Appalachia Official" and asa.map_display("") is None
    assert asa.platform_tag(("PC", "PS5")) == "crossplay" and asa.platform_tag(("PS5", "XSX")) == "console-only"
    assert asa.platform_tag(("PC", "WINGDK")) == "pc-only" and asa.platform_tag(()) is None
    official = asa.entry_of(_d(), True)
    t = asa.parse(official.settings(), official.name)
    assert t.official is True and t.pve is True and t.modded is False and t.battleye is True
    assert t.tags == ["official", "pve", "crossplay", "vanilla", "battleye", "cluster"] and t.game_time == "day 63"
    modded = asa.entry_of(_d(official="0", pve=0, plat="PC", mods="947033,935408", cluster="",
                             name="SquirtleArk.com PVE+ No Wipe | discord.gg/squirtle"), False)
    t2 = asa.parse(modded.settings(), modded.name)
    assert t2.tags == ["community", "pvp", "pc-only", "modded", "battleye"] and t2.discord == "discord.gg/squirtle"
    assert modded.settings()["mod_ids"] == "947033,935408" and modded.settings()["mod_count"] == "2"


def test_listed_dedupes_and_maps(monkeypatch):
    async def fake_fetch(client=None):
        return [asa.entry_of(_d(), True), asa.entry_of(_d(official="0", name="dup"), False),
                asa.entry_of(_d(ip="5.6.7.8", official="0", pw=1, players=4), False)]
    monkeypatch.setattr(asa, "fetch", fake_fetch)
    listed = asyncio.run(asa.listed())
    assert [(s.ip, s.name, s.password) for s in listed] == [("1.2.3.4", "EU-PVE-TheIsland6600", False),
                                                           ("5.6.7.8", "EU-PVE-TheIsland6600", True)]
    info = asa.info_for(listed[1])
    assert info.players == 4 and info.max_players == 70 and info.password is True and info.version == "103.5"
    assert asa.entry_for(listed[0]).official is True
