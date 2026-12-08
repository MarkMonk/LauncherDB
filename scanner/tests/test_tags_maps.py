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
