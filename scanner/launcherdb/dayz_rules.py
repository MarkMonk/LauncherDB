"""Decode the mod list DayZ servers embed in their A2S_RULES response.

DayZ (like Arma 3) packs a binary blob into rules whose keys are two bytes
(chunk index, chunk count). The chunks are joined in order, unescaped, then
parsed:

    u32  protocol version (little-endian)
    u8   mod count
    per mod:
        u32  hash
        u8   flags  (0x10 = DLC, low nibble = byte length of the Workshop ID)
        ...  Workshop ID, little-endian unsigned, that many bytes
        u8   name length, then the name
    u8   signature count, then (u8 length + bytes) per signature
    u8   description length, then the description
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


class RulesDecodeError(Exception):
    pass


@dataclass
class Mod:
    workshop_id: int
    name: str
    hash: int
    dlc: bool
    load_order: int


@dataclass
class DayZRules:
    version: int
    mods: list[Mod]
    signatures: list[str]
    description: str
    rules: dict[str, str] = field(default_factory=dict)


def _is_chunk_key(key: bytes) -> bool:
    return len(key) == 2 and key[0] < 0x20 and key[1] < 0x20


def unescape(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0x01 and i + 1 < n:
            nxt = data[i + 1]
            if nxt == 0x01:
                out.append(0x01)
            elif nxt == 0x02:
                out.append(0x00)
            elif nxt == 0x03:
                out.append(0xFF)
            else:
                out.append(b)
                out.append(nxt)
            i += 2
            continue
        out.append(b)
        i += 1
    return bytes(out)


class _Cursor:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise RulesDecodeError("blob ended early")
        v = self.data[self.pos:self.pos + n]
        self.pos += n
        return v

    def u8(self) -> int:
        return self.take(1)[0]

    def u32(self) -> int:
        return int.from_bytes(self.take(4), "little")

    def text(self) -> str:
        return self.take(self.u8()).decode("utf-8", errors="replace")


def decode(raw_rules: list[tuple[bytes, bytes]]) -> DayZRules:
    chunks = []
    plain: dict[str, str] = {}
    for key, value in raw_rules:
        if _is_chunk_key(key):
            chunks.append((key[0], value))
        else:
            plain[key.decode("utf-8", errors="replace")] = value.decode("utf-8", errors="replace")
    if not chunks:
        raise RulesDecodeError("no binary chunks")

    chunks.sort(key=lambda c: c[0])
    blob = unescape(b"".join(v for _, v in chunks))

    c = _Cursor(blob)
    version = c.u32()
    mod_count = c.u8()
    mods = []
    for order in range(mod_count):
        mod_hash = c.u32()
        flags = c.u8()
        id_len = flags & 0x0F
        if id_len > 8:
            raise RulesDecodeError("workshop id too long")
        workshop_id = int.from_bytes(c.take(id_len), "little") if id_len else 0
        name = c.text()
        mods.append(Mod(workshop_id, name, mod_hash, bool(flags & 0x10), order))

    signatures: list[str] = []
    description = ""
    # Signatures and description are optional in practice; keep the mods if they're missing.
    try:
        for _ in range(c.u8()):
            signatures.append(c.text())
        description = c.text()
    except RulesDecodeError:
        pass

    return DayZRules(version, mods, signatures, description, plain)


def dlc_slug(name: str) -> str:
    """'DayZ Frostline' / 'Livonia DLC' -> 'frostline' / 'livonia' (what launchers use)."""
    words = [w for w in re.split(r"[^a-z0-9]+", name.lower()) if w and w not in ("dayz", "dlc")]
    return "-".join(words) or "dlc"


def encode_for_tests(version: int, mods: list[tuple], chunk_size: int = 124) -> list[tuple[bytes, bytes]]:
    """Build a rules list in the server's format. Used by the tests only. Each mod is
    (workshop_id, name) or (workshop_id, name, hash, is_dlc)."""
    body = bytearray(version.to_bytes(4, "little"))
    body.append(len(mods))
    for m in mods:
        wid, name = m[0], m[1]
        body += (m[2] if len(m) > 2 else 0x12345678).to_bytes(4, "little")
        id_bytes = wid.to_bytes(8, "little").rstrip(b"\x00") or b"\x00"
        body.append(len(id_bytes) | (0x10 if len(m) > 3 and m[3] else 0))
        body += id_bytes
        name_b = name.encode()
        body.append(len(name_b))
        body += name_b
    body.append(0)  # no signatures
    body.append(0)  # empty description

    escaped = bytearray()
    for b in body:
        if b == 0x01:
            escaped += b"\x01\x01"
        elif b == 0x00:
            escaped += b"\x01\x02"
        elif b == 0xFF:
            escaped += b"\x01\x03"
        else:
            escaped.append(b)

    pieces = [bytes(escaped[i:i + chunk_size]) for i in range(0, len(escaped), chunk_size)]
    return [(bytes([i + 1, len(pieces)]), p) for i, p in enumerate(pieces)] + [
        (b"allowedBuild", b"0"),
    ]
