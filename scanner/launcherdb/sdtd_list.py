"""7 Days to Die world settings from Steam's list (the `gametype` text).

Every server's list entry carries its settings as one base64 string: a row of integers, each of
variable length (first byte: continue bit 0x80, sign bit 0x40, 6 value bits; later bytes: 7 value
bits). Same reading as GameHub's parseSevenDaysTags (packages/games/src/sevendays.ts), which
worked out the positions against the servers' own rules in Dec 2026: the row is anchored on the
game port and max players, which the list also gives, and a row that doesn't line up gives None.
Read at every regular check, so the in-game day stays current; stored in servers.list_info.
"""
from __future__ import annotations

import base64
import binascii
import re

F = {"dayLength": 0, "killingMode": 6, "time": 7, "loot": 10, "maxZombies": 12, "landClaims": 13, "xp": 27,
     "bloodMoonEvery": 31, "port": 36, "maxPlayers": 39, "worldSize": 40, "flags": 45}   # V 3.x; V 2.x: one later
ROW = 46
FLAG_PASSWORD, FLAG_EAC = 1 << 7, 1 << 9
TICKS_PER_DAY = 24000
_B64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


def decode_row(text: str | None) -> tuple[list[int], list[int]] | None:
    """(signed numbers, the same numbers as plain 7-bit groups for the flag bits)."""
    text = (text or "").strip()
    if not text or len(text) > 512 or not _B64.match(text):
        return None
    try:
        data = base64.b64decode(text.rstrip("=") + "=" * (-len(text.rstrip("=")) % 4))
    except (binascii.Error, ValueError):
        return None
    values, raw, i = [], [], 0
    while i < len(data):
        b = data[i]
        i += 1
        negative, value, plain, shift = bool(b & 0x40), b & 0x3F, b & 0x7F, 6
        while b & 0x80:
            if i >= len(data) or shift > 34:
                return None
            b = data[i]
            i += 1
            value += (b & 0x7F) << shift
            plain += (b & 0x7F) << (shift + 1)
            shift += 7
        values.append(-value if negative else value)
        raw.append(plain)
    return values, raw


def parse(gametype: str | None, game_port: int | None, max_players: int | None) -> dict | None:
    row = decode_row(gametype)
    if not row or not game_port:
        return None
    v, raw = row

    def get(i: int) -> int | None:
        return v[i] if i < len(v) else None
    off = next((o for o in range(4) if get(F["port"] + o) == game_port and get(F["maxPlayers"] + o) == max_players), None)
    if off is None:
        return None

    def within(key: str, low: int, high: int) -> int | None:
        x = get(F[key] + off)
        return x if x is not None and low <= x <= high else None
    time = within("time", 0, 10 ** 10)
    flags = raw[F["flags"] + off] if len(v) == ROW + off else None
    return {
        "day": None if time is None else time // TICKS_PER_DAY + 1,
        "hour": None if time is None else time % TICKS_PER_DAY // 1000,
        "killingMode": within("killingMode", 0, 3),
        "bloodMoonEvery": within("bloodMoonEvery", 0, 1000),
        "xp": within("xp", 1, 100_000), "loot": within("loot", 1, 100_000),
        "dayLength": within("dayLength", 1, 10_000), "worldSize": within("worldSize", 1024, 100_000),
        "landClaims": within("landClaims", 0, 10_000), "maxZombies": within("maxZombies", 0, 100_000),
        "eac": None if flags is None else bool(flags & FLAG_EAC),
        "password": None if flags is None else bool(flags & FLAG_PASSWORD),
    }
