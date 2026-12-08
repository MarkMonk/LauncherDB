from launcherdb import farms, steam


def ls(ip, port, players=0, name="Server", map_="chernarusplus"):
    return steam.ListedServer(ip, port, port - 1, None, name, map_, "1.28.1", players, 60, "")


def test_script_of():
    assert farms.script_of("DayZ 中文服务器 PvE") == "han"
    assert farms.script_of("日本サーバー") == "kana"
    assert farms.script_of("한국 서버") == "hangul"
    assert farms.script_of("[EU] Hardcore") is None
    assert farms.script_of(None) is None


def test_split_separates_farms_and_keeps_occupied_listings():
    farm = [ls("6.6.6.6", 27000 + i, name="农场服务器") for i in range(200)]
    farm[5] = ls("6.6.6.6", 27005, players=12, name="Real one on farm IP")   # 1 of 200 occupied
    busy_host = [ls("7.7.7.7", 27000 + i, players=i % 3) for i in range(80)]  # many, but not empty
    small = [ls("8.8.8.8", 27016), ls("8.8.8.8", 27116)]
    real, farm_map = farms.split(farm + busy_host + small)

    assert set(farm_map) == {"6.6.6.6"}
    f = farm_map["6.6.6.6"]
    assert f.count == 200 and f.empty == 199 and f.steam_players == 12
    assert f.scripts["han"] == 199
    assert f.maps == ["chernarusplus"] and len(f.name_samples) == 2
    assert [s.query_port for s in f.sample(3)] == [27000, 27001, 27002]
    assert len(real) == 1 + 80 + 2
    assert any(s.name == "Real one on farm IP" for s in real)
