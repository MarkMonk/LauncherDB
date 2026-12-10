from launcherdb import dayz_tags, maps


def test_parse_full_tag_string():
    t = dayz_tags.parse("battleye,no3rd,external,privHive,shard,lqs12,etm6.000000,entm8.000000,mod,1.28.159135,8:42")
    assert t.perspective == "1PP"
    assert t.battleye and t.private_hive and t.shard and t.modded
    assert t.official is False
    assert t.queue == 12
    assert t.time_accel == 6.0 and t.night_accel == 8.0
    assert t.game_time == "08:42"
    assert "1.28.159135" not in t.tags and "lqs12" not in t.tags
    assert "privhive" in t.tags


def test_official_server_has_no_private_hive():
    t = dayz_tags.parse("battleye,shard,lqs0,etm4.000000,entm6.000000,1.28.159135,14:05")
    assert t.official is True and t.private_hive is False
    assert t.perspective == "3PP" and t.queue == 0 and t.modded is False


def test_empty_tags():
    t = dayz_tags.parse("")
    assert t.perspective is None and t.official is None and t.tags == []


def test_map_display_names():
    assert maps.display_name("enoch") == "Livonia"
    assert maps.display_name("ChernarusPlus") == "Chernarus"
    assert maps.display_name("chernarusplusgloom") == "Chernarus"
    assert maps.display_name("namalsk_winter") == "Namalsk"
    assert maps.display_name("deerisle_v5") == "Deer Isle"     # prefix fallback
    assert maps.display_name("some_new_map") == "Some New Map"  # unknown: tidied raw name
    assert maps.display_name("", "[EU] Livonia PvE | 1PP") == "Livonia"
    assert maps.display_name("", "My cool server") is None
    assert maps.display_name(None) is None


def test_rust_tags():
    import datetime as dt

    from launcherdb import rust_tags
    t = rust_tags.parse("mp100,cp1,ptrak,qp4,v2519,^w^v^d,^o^z,EU,hAssemblyHash,stok,born1714136700,gmvanilla,cs0",
                        "Some server")
    assert (t.max_players, t.players, t.queue, t.protocol) == (100, 1, 4, 2519)
    assert t.born == dt.datetime(2024, 4, 26, 13, 5, tzinfo=dt.timezone.utc)
    assert (t.wipe_schedule, t.difficulty, t.region, t.framework, t.game_mode) == \
        ("weekly", "vanilla", "EU", "oxide", "vanilla")
    assert t.modded and not t.pve and not t.official
    assert t.tags == ["weekly", "vanilla", "training", "oxide", "modded", "EU", "gm:vanilla"]
    # written-out tags (older servers), PvE, restarting, official by name
    t = rust_tags.parse("mp50,cp0,monthly,pve,NA,strst", "[US] Facepunch Monthly")
    assert (t.wipe_schedule, t.pve, t.restarting, t.official, t.modded) == ("monthly", True, True, True, False)
    assert rust_tags.parse("", None).tags == []
    assert rust_tags.parse("born12", None).born is None          # not a real time


def test_7dtd_settings():
    from launcherdb import sdtd
    t = sdtd.parse({"ServerDescription": "x", "ServerWebsiteURL": "https://discord.gg/abc", "region": "NorthAmericaEast",
                    "Language": "English", "GameDifficulty": "5", "PlayerKillingMode": "3", "EACEnabled": "false",
                    "AllowCrossplay": "True", "IsPasswordProtected": "False", "CurrentServerTime": "23999"})
    assert t.discord == "discord.gg/abc" and t.day == 1 and t.crossplay and t.eac is False
    assert t.tags == ["language:english", "region:northamericaeast", "difficulty:5", "pvp:everyone", "crossplay"]
    assert t.official is False and sdtd.parse({}).tags == []


def test_scum_names():
    from launcherdb import scum
    assert scum.is_official("SCUM Server Official Hardcore #2 - US East")
    assert scum.is_official("SCUM Official Global - Europe")
    assert not scum.is_official("Not SCUM Official fan server")
    t = scum.parse({}, "", "[EU] Wasteland | PVP/PVE | x2.5 | Vanilla+ | RP")
    assert t.tags == ["pvp-pve", "vanilla", "roleplay", "loot:x2.5"] and t.loot == 2.5 and t.official is False
    assert scum.parse(None, "", "Hard Core 5x PvP").tags == ["pvp", "hardcore", "loot:x5"]
    assert scum.parse(None, "", "Server 1 of 64x").tags == []             # 64x isn't a loot multiplier
    assert scum.parse({"Discord": "https://discord.gg/abc"}, "", "x").discord == "discord.gg/abc"
    assert scum.parse(None, "pvp:on,region:eu,junk", "n").tags == ["pvp:on", "region:eu"]
