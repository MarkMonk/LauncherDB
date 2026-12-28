"""SCUM master list parsing. Record builder and captured records follow GameQ's tests
(github.com/SoftCreatRMedia/GameQ, records captured from proxy-2 on 2026-10-07)."""
import asyncio
import struct

import pytest

from launcherdb import scum_master


def record(name=b"SCUM Test Server", long=False, port=7777, players=7, max_players=64, ip=(203, 0, 113, 5),
           cls=1, end=b"\x00\xef\xbe", flags=0x40):
    return (bytes(reversed(ip)) + struct.pack("<H", port) + bytes([cls]) + b"\xad\xde"
            + (b"\x43\x53\x01" if long else b"") + bytes([players, max_players, flags])
            + (b"\x00" if long else b"") + struct.pack("<b", 2) + struct.pack("<f", 13.5)
            + struct.pack("<f", 30.5) + b"\x00\x00" + struct.pack("<IBB", 160241 << 4, 4, 3)
            + bytes([len(name)]) + name + end)


def reply(*records):
    body = b"".join(records)
    return struct.pack("<I", len(body)) + body


CAPTURED = [
    ("057100cb6e1b00adde435301728060000015b28b41410c6c410000101f2700040359" + "53" * 89 + "00efbe",
     7022, 89, True, 114, 128, "17:27", 14.75, "1.3.4.0.160241"),
    ("057100cb667d01adde435301040a400000cd831441ec75f0410000101f2700040323" + "53" * 35 + "00efbe",
     32102, 35, True, 4, 10, "09:16", 30.06, "1.3.4.0.160241"),
    ("057100cbe61b02adde00400000c82d6140750fa04078e441691e0001032d" + "53" * 45 + "00efbe",
     7142, 45, False, 0, 64, "03:31", 5.0, "1.3.1.0.124564"),
    ("057100cb5a1b01adde000a0000eb2d0441552ca040000060d91a0202020453535353efbe",
     7002, 4, False, 0, 10, "08:15", 5.01, "1.2.2.2.109974"),
]


@pytest.mark.parametrize("hexrec,port,n,long,players,maxp,clock,tps,version", CAPTURED)
def test_captured_records(hexrec, port, n, long, players, maxp, clock, tps, version):
    (r,) = scum_master.parse(reply(bytes.fromhex(hexrec)))
    assert (r.ip, r.port, r.name, r.long, r.players, r.max_players, r.clock, r.version) == \
        ("203.0.113.5", port, "S" * n, long, players, maxp, clock, version)
    assert abs(r.tps - tps) < 0.01


def test_mixed_records_keep_boundaries():
    names = [b"Older server", b"New server", "Überlebende 日本".encode(), b"L" * 35]
    recs = scum_master.parse(reply(record(names[0], False, 7001, end=b"\xef\xbe"), record(names[1], True, 7002),
                                   record(names[2], False, 7003), record(names[3], True, 7004)))
    assert [r.name for r in recs] == [n.decode() for n in names]
    assert [r.long for r in recs] == [False, True, False, True]
    assert all((r.players, r.max_players, r.playstyle, r.flags, r.server_class) == (7, 64, 2, 64, 1) for r in recs)
    assert recs[0].settings() == {"server_class": "1", "playstyle": "2", "flags": "64", "tps": "30.5",
                                  "time": "13:30", "record": "short"}


def test_password_lock():
    """Flags of servers compared with the in-game list on 28 Dec 2026."""
    for flags, locked in [(98, True), (34, True), (112, False), (96, False)]:
        for long in (False, True):
            (r,) = scum_master.parse(reply(record(long=long, flags=flags)))
            assert (r.flags, r.password) == (flags, locked)


def test_malformed_replies_are_rejected():
    with pytest.raises(ValueError):
        scum_master.parse(reply(record())[:-1])                      # length prefix wrong
    with pytest.raises(ValueError):
        scum_master.parse(reply(b"x" * 600))                         # nothing readable
    with pytest.raises(ValueError):                                  # mostly unreadable
        scum_master.parse(reply(record(), b"\x01" * 5000, record(port=7002), record(port=7003)))
    assert scum_master.parse(reply()) == []


def test_unreadable_records_are_skipped():
    odd = bytearray(record(b"Strange new layout", port=7002))
    odd[9:9] = b"\x99\x99\x99\x99\x99"                               # five unknown bytes: no longer fits
    tricky = b"zz\x01\x02\x03\x04\x05\x06\x07\xad\xdeyy"              # a marker that doesn't start a record
    skipped = []
    recs = scum_master.parse(reply(record(port=7001), bytes(odd), tricky, record(port=7003), record(port=7004)),
                             skipped)
    assert [r.port for r in recs] == [7001, 7003, 7004]
    assert len(skipped) == 1 and skipped[0][1] == len(odd) + len(tricky)
    assert skipped[0][2].startswith(bytes(odd[:8]).hex())
    # a short unreadable tail after good records is dropped
    skipped = []
    assert [r.port for r in scum_master.parse(reply(record(), b"truncated"), skipped)] == [7777]
    assert skipped[0][1] == 9
    # a bad record first, good ones after
    bad = bytearray(record())
    bad[7:9] = b"\x00\x00"
    assert [r.port for r in scum_master.parse(reply(bytes(bad), record(port=7005), record(port=7006)))] == [7005, 7006]


@pytest.mark.asyncio
async def test_fetch_falls_back_to_the_next_proxy(monkeypatch):
    from launcherdb import config
    monkeypatch.setattr(config, "SCUM_MASTER_SERVERS", ["a:405", "b:405"])
    monkeypatch.setattr(scum_master, "_seen", scum_master.collections.deque(maxlen=6))
    monkeypatch.setattr(scum_master, "_load_seen", lambda: None)
    monkeypatch.setattr(scum_master, "_save_seen", lambda: None)
    asked = []

    async def ask(host, port, timeout):
        asked.append(host)
        if host == "a":
            raise asyncio.TimeoutError()
        return reply(record(), record(port=7780))

    monkeypatch.setattr(scum_master, "_ask", ask)
    listed = await scum_master.listed()
    assert sorted(asked) == ["a", "b"] and [s.query_port for s in listed] == [7777, 7780]
    info = scum_master.info_for(listed[0])
    assert (info.players, info.max_players, info.version, info.keywords) == (7, 64, "1.3.4.0.160241", "playstyle:2")


@pytest.mark.asyncio
async def test_a_frozen_proxy_is_not_trusted(monkeypatch):
    """20 Dec 2026: proxy-2 served the same snapshot for 14 hours."""
    from launcherdb import config
    monkeypatch.setattr(config, "SCUM_MASTER_SERVERS", ["a:405", "b:405"])
    monkeypatch.setattr(scum_master, "_seen", scum_master.collections.deque(maxlen=6))
    monkeypatch.setattr(scum_master, "_load_seen", lambda: None)
    monkeypatch.setattr(scum_master, "_save_seen", lambda: None)
    frozen = reply(record(players=9))
    lists = {"a": [frozen, frozen, frozen], "b": [frozen, reply(record(players=12), record(port=7780)), frozen]}

    async def ask(host, port, timeout):
        return lists[host].pop(0)

    monkeypatch.setattr(scum_master, "_ask", ask)
    first = await scum_master.fetch()                 # nothing to compare with yet: taken
    assert [r.players for r in first] == [9]
    second = await scum_master.fetch()                # "a" is unchanged, "b" moved on: use "b"
    assert [r.players for r in second] == [12, 7] and scum_master._good == "b:405"
    with pytest.raises(scum_master.StaleList) as e:   # both now return lists seen before: stale
        await scum_master.fetch()
    assert str(e.value).startswith(scum_master.STALE_PREFIX)


def test_fingerprint_ignores_order():
    a, b = scum_master.parse(reply(record(), record(port=7780))), scum_master.parse(reply(record(port=7780), record()))
    assert scum_master.fingerprint(a) == scum_master.fingerprint(b)
    assert scum_master.fingerprint(a) != scum_master.fingerprint(scum_master.parse(reply(record(players=8), record(port=7780))))


@pytest.mark.asyncio
async def test_every_proxy_failing_is_an_error(monkeypatch):
    from launcherdb import config
    monkeypatch.setattr(scum_master, "_load_seen", lambda: None)
    monkeypatch.setattr(config, "SCUM_MASTER_SERVERS", ["a:405", "b:405"])

    async def ask(host, port, timeout):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(scum_master, "_ask", ask)
    with pytest.raises(RuntimeError, match="no SCUM master proxy answered"):
        await scum_master.fetch()

