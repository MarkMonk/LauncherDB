from launcherdb import probe_ark


def _srv(ip, port, players, maxp=70, mapn="TheIsland_WP", pve=0, mods="", lu="1797700000", official=1):
    return {"Name": f"NA-PVP-{ip}", "IP": ip, "Port": port, "NumPlayers": players, "MaxPlayers": maxp,
            "MapName": mapn, "SessionIsPve": pve, "HasPassword": 0, "Battleye": 1, "PlatformType": "All",
            "GameMode": "", "BuildId": 77, "MinorBuildId": 3, "ClusterId": "c1" if official else "",
            "ModIDs": mods, "LastUpdated": lu, "IsOfficial": official}


def test_summarise_and_changes():
    a = [_srv("1.1.1.1", 7777, 70), _srv("1.1.1.2", 7777, 5, mapn="ScorchedEarth_WP", pve=1, mods="928793,900062"),
         _srv("1.1.1.3", 7777, 0, mods="928793")]
    s = probe_ark.summarise(a)
    assert s["servers"] == 3 and s["players"] == 75 and s["with_players"] == 2 and s["full"] == 1
    assert s["pve"] == {"False": 2, "True": 1} and s["with_mods"] == 2 and s["mod_ids_distinct"] == 2
    assert s["mods_top"][0] == ["928793", 2] and s["players_buckets"]["70+"] == 1
    assert s["maps_by_players"][0] == ["TheIsland_WP", 70] and s["clusters"] == 1
    b = [_srv("1.1.1.1", 7777, 68, lu="1797700240"), _srv("1.1.1.2", 7777, 5), _srv("9.9.9.9", 7777, 1)]
    c = probe_ark.changes(a, b)
    assert c == {"kept": 2, "gone": 1, "new": 1, "players_changed": 1, "last_updated_changed": 1}
    assert probe_ark._mods(["1", "2"]) == ["1", "2"] and probe_ark._int("12.0") == 12 and probe_ark._int(None) == 0
