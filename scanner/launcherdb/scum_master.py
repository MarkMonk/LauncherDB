"""SCUM's own server list (SCUM servers are not on Steam's list and answer no A2S queries).

The in-game browser reads every server from Gamepires' master-list proxies
(proxy-1/2/3.scum.masterserver.info, TCP port 405): send b"LST\\0\\0", get back a 4-byte
little-endian payload length and then one record per server. Layout (as read by GameQ,
which tests it against records captured from the proxies in Oct 2026):

    +0   4  IPv4 address, bytes reversed
    +4   2  port players connect to (little-endian)
    +6   1  server class
    +7   2  marker AD DE
    short record                      long record (newer servers; +4 on later fields)
    +9   players                      +12 players
    +10  max players                  +13 max players
    +11  flags                        +14 flags
    +12  play style (signed)          +16
    +13  in-game time, float hours    +17
    +17  ticks per second, float      +21
    +23  version: u32 build, minor, major
    +29  name length, then the name  +33 / +34
    then 00 EF BE (very old builds: EF BE)

A long record has 53 01 at +10 and 00 at +15. Records can't be found by searching the
blob (a name could contain anything), so they are walked one after another; a record that
doesn't fit the layout makes the whole reply unusable (we then try the next proxy).

One reply carries every server's player count, so a SCUM check is a single request:
the list's count is stored as both the listed and the server's own count.
"""
from __future__ import annotations

import asyncio
import logging
import math
import struct
from dataclasses import dataclass

from . import a2s, config, steam

log = logging.getLogger(__name__)

QUERY = b"LST\x00\x00"
MAX_REPLY = 16 * 1024 * 1024
MARKER = b"\xad\xde"
END = b"\x00\xef\xbe"
OLD_END = b"\xef\xbe"


@dataclass
class Record:
    ip: str
    port: int
    server_class: int
    players: int
    max_players: int
    flags: int
    playstyle: int
    time: float          # in-game hour, e.g. 13.5 = 13:30
    tps: float           # server ticks per second (performance)
    version: str
    name: str
    long: bool

    @property
    def clock(self) -> str:
        if not math.isfinite(self.time):
            return ""
        return f"{int(self.time) % 24:02d}:{int((self.time - int(self.time)) * 60):02d}"

    def settings(self) -> dict[str, str]:
        return {"server_class": str(self.server_class), "playstyle": str(self.playstyle),
                "flags": str(self.flags), "tps": f"{self.tps:.1f}" if math.isfinite(self.tps) else "",
                "time": self.clock,
                "record": "long" if self.long else "short"}


def _end(blob: bytes, pos: int, name_at: int) -> int | None:
    if len(blob) < pos + name_at:
        return None
    t = pos + name_at + blob[pos + name_at - 1]
    if blob[t:t + 3] == END:
        return t + 3
    if blob[t:t + 2] == OLD_END:
        return t + 2
    return None


def _layout(blob: bytes, pos: int) -> tuple[bool, int] | None:
    if len(blob) < pos + 30 or blob[pos + 7:pos + 9] != MARKER:
        return None
    short_end, long_end = _end(blob, pos, 30), _end(blob, pos, 34)
    if short_end is None and long_end is None:
        return None
    if long_end is not None and (short_end is None or (blob[pos + 10:pos + 12] == b"\x53\x01"
                                                       and blob[pos + 15] == 0)):
        return True, long_end
    return False, short_end


def _record(blob: bytes, pos: int, long: bool) -> Record:
    f = 4 if long else 0
    p = 3 if long else 0
    n = blob[pos + 29 + f]
    (time_,) = struct.unpack_from("<f", blob, pos + 13 + f)
    (tps,) = struct.unpack_from("<f", blob, pos + 17 + f)
    build, minor, major = struct.unpack_from("<IBB", blob, pos + 23 + f)
    raw_name = blob[pos + 30 + f:pos + 30 + f + n]
    return Record(
        ip=".".join(str(b) for b in reversed(blob[pos:pos + 4])),
        port=struct.unpack_from("<H", blob, pos + 4)[0],
        server_class=blob[pos + 6],
        players=blob[pos + 9 + p],
        max_players=blob[pos + 10 + p],
        flags=blob[pos + 11 + p],
        playstyle=struct.unpack_from("<b", blob, pos + 12 + f)[0],
        time=time_, tps=tps,
        version=f"1.{major}.{minor}.{build >> 24}.{(build & 0xFFFFFF) >> 4}",
        name=a2s.decode_text(raw_name).strip(),
        long=long,
    )


def parse(reply: bytes) -> list[Record]:
    """Every record in a proxy reply (length prefix included). ValueError if malformed."""
    if len(reply) < 4 or struct.unpack_from("<I", reply)[0] != len(reply) - 4:
        raise ValueError("length prefix doesn't match the reply")
    out, pos = [], 4
    while pos < len(reply):
        lay = _layout(reply, pos)
        if lay is None:
            raise ValueError(f"record at byte {pos} doesn't fit the known layout "
                             f"({len(out)} read before it)")
        long, end = lay
        out.append(_record(reply, pos, long))
        pos = end
    return out


async def _ask(host: str, port: int, timeout: float) -> bytes:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        writer.write(QUERY)
        await writer.drain()
        head = await asyncio.wait_for(reader.readexactly(4), timeout)
        size = struct.unpack("<I", head)[0]
        if size > MAX_REPLY:
            raise ValueError(f"reply of {size} bytes is too big")
        body = await asyncio.wait_for(reader.readexactly(size), timeout * 4)
        return head + body
    finally:
        writer.close()


_good: str | None = None   # the proxy that answered last time is asked first


async def fetch() -> list[Record]:
    """The full list from the first proxy that answers with a well-formed reply (the one that
    worked last time first: proxy-1 has been timing out)."""
    global _good
    errors = []
    order = sorted(config.SCUM_MASTER_SERVERS, key=lambda a: a != _good)
    for addr in order:
        host, _, port = addr.rpartition(":")
        try:
            recs = parse(await _ask(host, int(port), config.SCUM_MASTER_TIMEOUT))
            log.info("SCUM master list from %s: %d servers", addr, len(recs))
            _good = addr
            return recs
        except Exception as e:  # noqa: BLE001 - try the next proxy
            errors.append(f"{addr}: {type(e).__name__}: {e}")
            log.warning("SCUM master %s failed: %s: %s", addr, type(e).__name__, e)
    raise RuntimeError("no SCUM master proxy answered: " + "; ".join(errors))


_last: dict[tuple[str, int], Record] = {}


async def listed() -> list[steam.ListedServer]:
    """The master list as ListedServer entries (what the rest of the scanner works with)."""
    recs = await fetch()
    _last.clear()
    out = []
    for r in recs:
        if (r.ip, r.port) in _last:
            continue
        _last[(r.ip, r.port)] = r
        out.append(steam.ListedServer(r.ip, r.port, r.port, None, r.name, "SCUM", r.version,
                                      r.players, r.max_players, f"playstyle:{r.playstyle}"))
    return out


def record_for(s: steam.ListedServer) -> Record | None:
    return _last.get((s.ip, s.query_port))


def info_for(s: steam.ListedServer) -> a2s.ServerInfo | None:
    """What an A2S reply would have said, from the master record: being on the list means
    the server reported in to Gamepires recently."""
    r = record_for(s)
    if r is None:
        return None
    return a2s.ServerInfo(r.name, "SCUM", "SCUM", "SCUM", config.APP_ID, r.players, r.max_players, 0, "d", "w",
                          False, False, r.version, game_port=r.port, keywords=f"playstyle:{r.playstyle}")
