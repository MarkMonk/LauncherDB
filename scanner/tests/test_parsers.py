import struct

import pytest

from launcherdb import a2s, dayz_rules
from launcherdb.scan import perspective
from launcherdb.steam import _parse_server, _parse_workshop


def test_rules_round_trip_across_chunks():
    mods = [(1559212036, "CF"), (2116151222, "DayZ-Expansion-Bundle"), (1, "tiny id \x01\xff")]
    raw = dayz_rules.encode_for_tests(3, mods, chunk_size=10)
    assert sum(1 for k, _ in raw if len(k) == 2) > 3  # really split into several chunks
    decoded = dayz_rules.decode(list(reversed(raw)))  # order on the wire must not matter
    assert decoded.version == 3
    assert [(m.workshop_id, m.name) for m in decoded.mods] == mods
    assert [m.load_order for m in decoded.mods] == [0, 1, 2]
    assert decoded.rules == {"allowedBuild": "0"}


def test_rules_without_chunks_raises():
    with pytest.raises(dayz_rules.RulesDecodeError):
        dayz_rules.decode([(b"allowedBuild", b"0")])


def test_rules_truncated_blob_raises():
    raw = dayz_rules.encode_for_tests(3, [(1559212036, "CF")])
    key, value = raw[0]
    with pytest.raises(dayz_rules.RulesDecodeError):
        dayz_rules.decode([(key, value[:8])])


def test_unescape():
    assert dayz_rules.unescape(b"a\x01\x01b\x01\x02c\x01\x03") == b"a\x01b\x00c\xff"


def _info_payload(extra: bytes = b"") -> bytes:
    return (
        b"I\x11" + b"My Server\x00" + b"chernarusplus\x00" + b"dayz\x00" + b"DayZ\x00"
        + struct.pack("<H", 0) + bytes([42, 60, 0]) + b"dw" + bytes([0, 1]) + b"1.29.163047\x00" + extra
    )


def test_parse_info_with_edf():
    edf = bytes([0x80 | 0x10 | 0x20]) + struct.pack("<H", 2302) + struct.pack("<Q", 90285738202480659) \
        + b"battleye,no3rd,external,privHive\x00"
    info = a2s.parse_info(_info_payload(edf))
    assert (info.name, info.map, info.players, info.max_players) == ("My Server", "chernarusplus", 42, 60)
    assert info.game_port == 2302
    assert info.steam_id == 90285738202480659
    assert perspective(info.keywords) == "1PP"
    assert info.password is False and info.vac is True


def test_parse_rules():
    payload = b"E" + struct.pack("<H", 2) + b"a\x00b\x00c\x00d\x00"
    assert a2s.parse_rules(payload) == [(b"a", b"b"), (b"c", b"d")]


def test_perspective():
    assert perspective("battleye,external") == "3PP"
    assert perspective("") is None


def test_parse_listed_server():
    s = _parse_server({"addr": "1.2.3.4:27016", "gameport": 2302, "steamid": "90285738202480659",
                       "name": "X", "map": "ChernarusPlus", "players": 5, "max_players": 60,
                       "version": "1.29", "gametype": "no3rd"})
    assert (s.ip, s.query_port, s.game_port, s.map) == ("1.2.3.4", 27016, 2302, "chernarusplus")
    assert _parse_server({"addr": "bad"}) is None


def test_parse_workshop():
    item = _parse_workshop({"publishedfileid": "1559212036", "result": 1, "title": "CF",
                            "creator": "7656", "file_size": "1234", "visibility": 0,
                            "subscriptions": 10, "children": [{"publishedfileid": "1"}],
                            "tags": [{"tag": "Mod"}]})
    assert (item.workshop_id, item.status, item.file_size, item.requires, item.tags) == \
        (1559212036, "public", 1234, [1], ["Mod"])
    assert _parse_workshop({"publishedfileid": "5", "result": 9}).status == "removed"


@pytest.mark.asyncio
async def test_query_info_against_local_udp_server():
    """Full round trip including a challenge and a split rules response."""
    import asyncio

    rules_payload = b"E" + struct.pack("<H", 1) + b"key\x00" + b"v" * 2000 + b"\x00"
    full = b"\xff\xff\xff\xff" + rules_payload
    halves = [full[:1200], full[1200:]]

    class Server(asyncio.DatagramProtocol):
        def connection_made(self, t):
            self.t = t

        def datagram_received(self, data, addr):
            if data.startswith(b"\xff\xff\xff\xffTSource") and not data.endswith(b"CHAL"):
                self.t.sendto(b"\xff\xff\xff\xffA" + b"CHAL", addr)
            elif data.startswith(b"\xff\xff\xff\xffT"):
                self.t.sendto(b"\xff\xff\xff\xff" + _info_payload(), addr)
            elif data.startswith(b"\xff\xff\xff\xffV"):
                for i, h in enumerate(halves):
                    self.t.sendto(b"\xfe\xff\xff\xff" + struct.pack("<iBBH", 7, 2, i, 1248) + h, addr)

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(Server, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    try:
        info = await a2s.query_info("127.0.0.1", port, 2)
        assert info.name == "My Server"
        rules = await a2s.query_rules("127.0.0.1", port, 2)
        assert rules == [(b"key", b"v" * 2000)]
    finally:
        transport.close()


def _make(n, tag):
    return [{"addr": f"10.{tag}.{i // 250}.{i % 250}:27016"} for i in range(n)]


@pytest.mark.asyncio
async def test_server_list_splits_until_under_cap(monkeypatch):
    from launcherdb import steam

    async def fake_get_list(client, f):
        if f == "\\appid\\221100":
            return _make(9999, 0)
        if f.endswith("\\map\\chernarusplus"):
            return _make(9999, 1)  # still capped: must split on noplayers
        if f.endswith("\\map\\chernarusplus\\noplayers\\1"):
            return _make(4000, 2)
        if f.endswith("\\map\\chernarusplus\\nor\\1\\noplayers\\1"):
            return _make(7000, 3)
        if "\\nor\\" in f and "\\map\\enoch" in f:
            return _make(500, 4)
        return []

    monkeypatch.setattr(steam, "_get_list", fake_get_list)
    servers = await steam.get_server_list(None)
    # Capped responses are kept too, so nothing they listed is lost.
    assert len(servers) == 9999 + 9999 + 4000 + 7000 + 500


@pytest.mark.asyncio
async def test_broken_split_keeps_capped_rows_and_tries_next(monkeypatch):
    """Steam returns nothing for both password=1 halves; that must not drop the servers."""
    from launcherdb import steam
    monkeypatch.setattr(steam, "SPLITS", [
        ("\\password\\1", "\\nor\\1\\password\\1"),   # broken: 0 + 0
        ("\\secure\\1", "\\nor\\1\\secure\\1"),       # works
    ])
    calls = []

    async def fake_get_list(client, f):
        calls.append(f)
        if f == "\\appid\\221100":
            return _make(9999, 0)
        if f.endswith("\\map\\enoch"):
            return _make(9999, 1)
        if f.endswith("\\map\\enoch\\secure\\1"):
            return _make(6000, 2)
        if f.endswith("\\map\\enoch\\nor\\1\\secure\\1"):
            return _make(5000, 3)
        return []

    monkeypatch.setattr(steam, "_get_list", fake_get_list)
    servers = await steam.get_server_list(None)
    assert len(servers) == 9999 + 9999 + 6000 + 5000
    assert any(c.endswith("\\map\\enoch\\password\\1") for c in calls)


@pytest.mark.asyncio
async def test_request_budget_stops_splitting(monkeypatch):
    from launcherdb import config, steam
    monkeypatch.setattr(config, "STEAM_LIST_MAX_REQUESTS", 5)
    calls = []

    async def fake_get_list(client, f):
        calls.append(f)
        return _make(9999, len(calls) % 200)

    monkeypatch.setattr(steam, "_get_list", fake_get_list)
    servers = await steam.get_server_list(None)
    assert len(calls) == 5
    assert servers  # whatever was fetched is still returned


@pytest.mark.asyncio
async def test_rust_server_list_splits_without_maps(monkeypatch):
    from launcherdb import config, steam
    monkeypatch.setattr(config, "IS_DAYZ", False)
    monkeypatch.setattr(config, "APP_ID", 252490)
    calls = []

    async def fake_get_list(client, f):
        calls.append(f)
        if f == "\\appid\\252490":
            return _make(9999, 0)
        if f == "\\appid\\252490\\noplayers\\1":
            return _make(8000, 1)
        if f == "\\appid\\252490\\nor\\1\\noplayers\\1":
            return _make(3000, 2)
        return []

    monkeypatch.setattr(steam, "_get_list", fake_get_list)
    servers = await steam.get_server_list(None)
    assert not any("\\map\\" in c for c in calls)   # Rust isn't split by map
    assert len(servers) == 9999 + 8000 + 3000


def test_names_in_gbk_are_read_as_chinese_but_latin1_is_not():
    from launcherdb import farms
    from launcherdb.a2s import decode_text
    assert decode_text("[老王]全服直连MOD".encode("gbk")) == "[老王]全服直连MOD"
    assert farms.script_of(decode_text("全服MOD自动".encode("gbk"))) == "han"
    assert decode_text("全服MOD".encode("utf-8")) == "全服MOD"            # UTF-8 untouched
    for latin in ("Müller Ärger PvE", "Café Rust", "Pokéé x", "Señor Zombie"):
        assert farms.script_of(decode_text(latin.encode("latin-1"))) is None
