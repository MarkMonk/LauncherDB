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
    +11  flags (0x02: password)       +14 flags
    +12  play style (signed)          +16
    +13  in-game time, float hours    +17
    +17  ticks per second, float      +21
    +23  version: u32 build, minor, major
    +29  name length, then the name  +33 / +34
    then 00 EF BE (very old builds: EF BE)

A long record has 53 01 at +10 and 00 at +15. Records are walked one after another. A record
that doesn't fit the layout (on 15 Dec 2026 one appeared ~1,950 records in on every proxy) is
skipped: the walk resumes at the next AD DE marker where a record fits AND the record after it
fits too (or the reply ends), so a marker inside a name can't fool it. The skipped bytes are
logged in hex so the new layout can be worked out. A reply needing more than MAX_SKIPS skips,
or more than MAX_SKIPPED_SHARE of its bytes, is still rejected (we then try the next proxy).

One reply carries every server's player count, so a SCUM check is a single request:
the list's count is stored as both the listed and the server's own count.
"""
from __future__ import annotations

import asyncio
import collections
import datetime as _dt
import hashlib
import json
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
MAX_SKIPS = 20
FLAG_PASSWORD = 0x02      # checked against the in-game list on 28 Dec 2026 (4 locked, 4 open servers)
MAX_SKIPPED_SHARE = 0.02
TAIL_SLACK = 256          # unreadable bytes at the very end that are dropped quietly-ish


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
    def password(self) -> bool:
        return bool(self.flags & FLAG_PASSWORD)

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


def _fits_chain(blob: bytes, pos: int) -> bool:
    """A record fits at pos, and so does the next one (or the reply ends right after it)."""
    lay = _layout(blob, pos)
    if lay is None:
        return False
    end = lay[1]
    return end == len(blob) or _layout(blob, end) is not None


def _resync(blob: bytes, pos: int) -> int | None:
    """The next position after pos where records fit again, or None."""
    i = blob.find(MARKER, pos + 8)
    while i != -1:
        q = i - 7
        if q > pos and _fits_chain(blob, q):
            return q
        i = blob.find(MARKER, i + 1)
    return None


def parse(reply: bytes, skipped: list | None = None) -> list[Record]:
    """Every record in a proxy reply (length prefix included). Unreadable records are skipped
    (see the module notes); each skip is added to `skipped` as (byte, length, first bytes in hex).
    ValueError if the reply is malformed or too much of it is unreadable."""
    if len(reply) < 4 or struct.unpack_from("<I", reply)[0] != len(reply) - 4:
        raise ValueError("length prefix doesn't match the reply")
    out, pos, skips = [], 4, []
    while pos < len(reply):
        lay = _layout(reply, pos)
        if lay is None:
            nxt = _resync(reply, pos)
            if nxt is None:
                if out and len(reply) - pos <= TAIL_SLACK:
                    nxt = len(reply)
                else:
                    raise ValueError(f"record at byte {pos} doesn't fit the known layout "
                                     f"({len(out)} read before it, nothing readable after it)")
            skips.append((pos, nxt - pos, reply[pos:pos + 96].hex()))
            if len(skips) > MAX_SKIPS or sum(n for _, n, _ in skips) > MAX_SKIPPED_SHARE * len(reply) + 512:
                raise ValueError(f"too much of the reply doesn't fit the known layout "
                                 f"({len(skips)} gaps, first at byte {skips[0][0]})")
            pos = nxt
            continue
        long, end = lay
        out.append(_record(reply, pos, long))
        pos = end
    if skips and not out:
        raise ValueError("no record in the reply fits the known layout")
    if skipped is not None:
        skipped.extend(skips)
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


class StaleList(Exception):
    """Every proxy returned exactly the list of the previous check."""


STALE_PREFIX = "list stale"
_prev_fp: str | None = None       # fingerprint of the list used at the previous check
_prev_at: str | None = None       # when that list was taken
_seen: collections.deque = collections.deque(maxlen=24)   # fingerprints of every reply, per check (12 h)


META_KEY = "scum_list_fingerprints"


def _load_seen() -> None:
    """Fingerprints of recent checks, kept in meta so a restart doesn't forget them."""
    try:
        from . import db
        conn = db.connect()
        try:
            text = db.meta_get(conn, META_KEY)
        finally:
            conn.close()
        for fps in json.loads(text or "[]")[-_seen.maxlen:]:
            _seen.append(set(fps))
    except Exception:  # noqa: BLE001 - no history is fine: the check just has nothing to compare with
        log.warning("Could not load earlier SCUM list fingerprints", exc_info=True)


def _save_seen() -> None:
    try:
        from . import db
        conn = db.connect()
        try:
            db.meta_set(conn, META_KEY, json.dumps([sorted(x) for x in _seen]))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        log.warning("Could not save SCUM list fingerprints", exc_info=True)


def fingerprint(recs: list[Record]) -> str:
    """What the list says, whatever order a proxy sends it in: proxy-2 and proxy-3 served the
    same frozen snapshot in different orders. In-game clocks and tick rates move on every live
    server between checks, so an unchanged fingerprint means nothing was updated."""
    rows = sorted((r.ip, r.port, r.players, r.max_players, round(r.time, 2) if math.isfinite(r.time) else -1,
                   round(r.tps, 1) if math.isfinite(r.tps) else -1, r.name) for r in recs)
    return hashlib.sha1(repr(rows).encode()).hexdigest()[:12]


async def _one(addr: str) -> tuple[str, bytes, list[Record], list]:
    host, _, port = addr.rpartition(":")
    raw = await _ask(host, int(port), config.SCUM_MASTER_TIMEOUT)
    skipped: list = []
    return addr, raw, parse(raw, skipped), skipped


async def fetch() -> list[Record]:
    """The full list, asking every proxy at once. On 20 Dec 2026 proxy-2 kept serving the same
    snapshot for 14 hours (same 4,903 records, same player counts at every check), so a reply
    any proxy already gave in the last 24 checks (12 hours) is not trusted: a new one is used (the biggest
    if several are new); if no reply is new the check is refused as stale (StaleList), so the
    API keeps the previous data and no repeated history is written. The first check after a
    restart has nothing to compare with and takes the biggest reply."""
    global _good, _prev_fp, _prev_at
    if not _seen:
        _load_seen()
    replies, errors = [], []
    for res in await asyncio.gather(*(_one(a) for a in config.SCUM_MASTER_SERVERS), return_exceptions=True):
        if isinstance(res, BaseException):
            errors.append(f"{type(res).__name__}: {res}")
            continue
        addr, raw, recs, skipped = res
        fp = fingerprint(recs)
        old = any(fp in seen for seen in _seen)
        log.info("SCUM master list from %s: %d servers (%s%s)", addr, len(recs), fp,
                 ", same as an earlier check" if old else "")
        for at, n, head in skipped:
            log.warning("SCUM master list: skipped %d unreadable bytes at byte %d (new record layout?): %s",
                        n, at, head)
        replies.append((addr, fp, recs, old))
    if not replies:
        raise RuntimeError("no SCUM master proxy answered: " + "; ".join(errors))
    for e in errors:
        log.warning("SCUM master proxy failed: %s", e)
    _seen.append({r[1] for r in replies})
    _save_seen()
    fresh = [r for r in replies if not r[3]]
    if not fresh:
        log.warning("SCUM master lists unchanged on every proxy since %s: refusing the check as stale", _prev_at)
        raise StaleList(f"{STALE_PREFIX}: every SCUM master proxy returned the same list as the previous "
                        f"check (unchanged since {_prev_at}); nothing written, the API keeps the previous check")
    addr, fp, recs, _ = max(fresh, key=lambda r: len(r[2]))
    _good, _prev_fp = addr, fp
    _prev_at = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    log.info("SCUM master list used: %s, %d servers", addr, len(recs))
    return recs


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
                          r.password, False, r.version, game_port=r.port, keywords=f"playstyle:{r.playstyle}")
