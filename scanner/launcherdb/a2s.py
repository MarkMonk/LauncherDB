"""Minimal asyncio client for Steam's A2S_INFO, A2S_RULES and A2S_PLAYER queries.

Handles the challenge handshake and Source-style split packets, which is all
DayZ servers use. Compressed split packets (GoldSource / bz2) are not supported.
"""
from __future__ import annotations

import asyncio
import re
import struct
from dataclasses import dataclass, field

SINGLE = b"\xff\xff\xff\xff"
SPLIT = b"\xfe\xff\xff\xff"

A2S_INFO_REQUEST = SINGLE + b"TSource Engine Query\x00"
A2S_RULES_HEADER = SINGLE + b"V"
A2S_PLAYER_HEADER = SINGLE + b"U"
NO_CHALLENGE = b"\xff\xff\xff\xff"

INFO_RESPONSE = 0x49  # 'I'
RULES_RESPONSE = 0x45  # 'E'
PLAYER_RESPONSE = 0x44  # 'D'
CHALLENGE_RESPONSE = 0x41  # 'A'


class A2SError(Exception):
    pass


@dataclass
class ServerInfo:
    name: str
    map: str
    folder: str
    game: str
    app_id: int
    players: int
    max_players: int
    bots: int
    server_type: str
    environment: str
    password: bool
    vac: bool
    version: str
    game_port: int | None = None
    steam_id: int | None = None
    keywords: str = ""
    game_id: int | None = None
    rtt_ms: int | None = None   # reply time of the first request, from the scanner (see _query)


_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_GB_RUNS = re.compile(rb"[\x80-\xff]+")


def decode_text(b: bytes) -> str:
    """UTF-8, or GBK/GB18030 when the bytes are plainly Chinese text in that older encoding.

    Some Chinese servers (seen on 7 Days to Die) send their names in GBK, which decodes as
    UTF-8 to replacement characters, so the Chinese-name filter missed them. A name is read
    as GB18030 only when UTF-8 fails, every run of non-ASCII bytes is an even length of bytes
    in the GB2312 range (0xA1-0xFE, as Chinese characters are), and it gives at least two
    Chinese characters. An accented European name in Latin-1 has single high bytes between
    ASCII letters, so it fails the test and stays as before.
    """
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        pass
    runs = _GB_RUNS.findall(b)
    if runs and all(len(r) % 2 == 0 and min(r) >= 0xA1 for r in runs):
        try:
            g = b.decode("gb18030")
        except UnicodeDecodeError:
            g = None
        if g is not None and len(_HAN.findall(g)) >= 2:
            return g
    return b.decode("utf-8", errors="replace")


@dataclass
class _Reader:
    data: bytes
    pos: int = 0

    def byte(self) -> int:
        if self.pos >= len(self.data):
            raise A2SError("packet too short")
        v = self.data[self.pos]
        self.pos += 1
        return v

    def unpack(self, fmt: str):
        size = struct.calcsize(fmt)
        if self.pos + size > len(self.data):
            raise A2SError("packet too short")
        v = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += size
        return v[0] if len(v) == 1 else v

    def cstring_bytes(self) -> bytes:
        end = self.data.find(b"\x00", self.pos)
        if end < 0:
            raise A2SError("unterminated string")
        v = self.data[self.pos:end]
        self.pos = end + 1
        return v

    def cstring(self) -> str:
        return decode_text(self.cstring_bytes())

    def remaining(self) -> int:
        return len(self.data) - self.pos


def parse_info(payload: bytes) -> ServerInfo:
    """Parse an A2S_INFO response payload (after the 0xFFFFFFFF header)."""
    r = _Reader(payload)
    if r.byte() != INFO_RESPONSE:
        raise A2SError("not an info response")
    r.byte()  # protocol
    name = r.cstring()
    map_ = r.cstring()
    folder = r.cstring()
    game = r.cstring()
    app_id = r.unpack("<H")
    players = r.byte()
    max_players = r.byte()
    bots = r.byte()
    server_type = chr(r.byte())
    environment = chr(r.byte())
    password = r.byte() == 1
    vac = r.byte() == 1
    version = r.cstring()
    info = ServerInfo(
        name=name, map=map_, folder=folder, game=game, app_id=app_id,
        players=players, max_players=max_players, bots=bots,
        server_type=server_type, environment=environment,
        password=password, vac=vac, version=version,
    )
    if r.remaining():
        edf = r.byte()
        if edf & 0x80:
            info.game_port = r.unpack("<H")
        if edf & 0x10:
            info.steam_id = r.unpack("<Q")
        if edf & 0x40:
            r.unpack("<H")
            r.cstring()
        if edf & 0x20:
            info.keywords = r.cstring()
        if edf & 0x01:
            info.game_id = r.unpack("<Q")
    return info


def parse_rules(payload: bytes) -> list[tuple[bytes, bytes]]:
    """Parse an A2S_RULES response payload into raw (key, value) byte pairs."""
    r = _Reader(payload)
    if r.byte() != RULES_RESPONSE:
        raise A2SError("not a rules response")
    count = r.unpack("<H")
    rules = []
    for _ in range(count):
        if not r.remaining():
            break  # some servers report a larger count than they send
        key = r.cstring_bytes()
        value = r.cstring_bytes()
        rules.append((key, value))
    return rules


@dataclass
class Player:
    name: str
    score: int
    duration: float  # seconds connected


def parse_players(payload: bytes) -> list[Player]:
    """Parse an A2S_PLAYER response payload."""
    r = _Reader(payload)
    if r.byte() != PLAYER_RESPONSE:
        raise A2SError("not a player response")
    count = r.byte()
    players = []
    for _ in range(count):
        if not r.remaining():
            break  # some servers report a larger count than they send
        r.byte()  # index (often always 0)
        name = r.cstring()
        score = r.unpack("<l")
        duration = r.unpack("<f")
        players.append(Player(name, score, duration))
    return players


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.error: Exception | None = None

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        self.error = exc


async def _recv_payload(proto: _Protocol, timeout: float) -> bytes:
    """Receive one full response, joining split packets. Returns bytes after the header."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    parts: dict[int, bytes] = {}
    total = None
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError
        packet = await asyncio.wait_for(proto.queue.get(), remaining)
        if packet.startswith(SINGLE):
            return packet[4:]
        if packet.startswith(SPLIT):
            if len(packet) < 12:
                raise A2SError("short split packet")
            packet_id, total, number = struct.unpack_from("<iBB", packet, 4)
            if packet_id & 0x80000000:
                raise A2SError("compressed split packets not supported")
            parts[number] = packet[12:]  # skip header(4) id(4) total(1) number(1) size(2)
            if len(parts) == total:
                joined = b"".join(parts[i] for i in range(total))
                if not joined.startswith(SINGLE):
                    raise A2SError("bad joined packet")
                return joined[4:]
            continue
        raise A2SError("unknown packet header")


async def _query(host: str, port: int, build_request, timeout: float) -> tuple[bytes, float]:
    """Returns the reply payload and the seconds the first request took to answer.

    The first round trip is timed, not the last: DayZ answers queries on its server tick
    (about 50 ms), and a request sent straight after a challenge reply lands just after a
    tick, so its time is set by the tick, not the network (measured: medians of exactly
    49 / 99 / 149 ms by country). The first request arrives at a random point in the tick,
    so it reads network time plus 0-50 ms; the lowest reading of the day is close to the
    network time alone."""
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(
        _Protocol, remote_addr=(host, port)
    )
    try:
        challenge = None
        first = None
        for _ in range(3):  # initial request + up to two challenge rounds
            sent = loop.time()
            transport.sendto(build_request(challenge))
            payload = await _recv_payload(proto, timeout)
            if first is None:
                first = loop.time() - sent
            if payload[:1] == bytes([CHALLENGE_RESPONSE]) and len(payload) >= 5:
                challenge = payload[1:5]
                continue
            return payload, first
        raise A2SError("challenge loop")
    finally:
        transport.close()


async def query_info(host: str, port: int, timeout: float = 2.5) -> ServerInfo:
    def build(challenge):
        return A2S_INFO_REQUEST + (challenge or b"")

    payload, rtt = await _query(host, port, build, timeout)
    info = parse_info(payload)
    info.rtt_ms = round(rtt * 1000)
    return info


async def query_rules(host: str, port: int, timeout: float = 2.5) -> list[tuple[bytes, bytes]]:
    def build(challenge):
        return A2S_RULES_HEADER + (challenge or NO_CHALLENGE)

    return parse_rules((await _query(host, port, build, timeout))[0])


async def query_players(host: str, port: int, timeout: float = 2.5) -> list[Player]:
    def build(challenge):
        return A2S_PLAYER_HEADER + (challenge or NO_CHALLENGE)

    return parse_players((await _query(host, port, build, timeout))[0])
