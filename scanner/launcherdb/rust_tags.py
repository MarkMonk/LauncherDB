"""Rust's server keywords (Steam gametype / A2S keywords).

A Rust server's keywords look like
    mp100,cp1,ptrak,qp0,v2519,^w^v^d,^o^z,EU,hAssemblyHash,stok,born1714136700,gmvanilla,cs0
  mp / cp / qp   max players / current players / queue
  born           last wipe (Unix time): the save was created then
  v / cs         network protocol / build
  ts             team size limit (0 = none)
  pt             transport (rak, sw); st status (ok, rst = restarting); h assembly hash
  sc             system checks: +1 required of every player (TPM and Secure Boot, the browser's "Secure"
                 tag; server.useServerWideRequiredSystemConfig), +2 per player. Worked out on
                 28 Dec 2026: 9 servers Facepunch named as Secure sent sc3, 5 others sc2; not in its table
  gm             game mode (vanilla, softcore, hardcore, ...)
  ^x^y...        browser tags in compressed form (^w weekly, ^o Oxide, ^z modded, ...);
                 older servers write them out ("weekly,vanilla,EU")
  NA, EU, ...    region

Facepunch's tag table: https://wiki.facepunch.com/rust/server-browser-tags

Official servers carry no tag of their own outside the game's Official tab, so they are
recognised by name ("Facepunch ..."), the way Facepunch names them. The perspective,
time and shard fields exist so the rest of the scanner can treat Rust and DayZ alike.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

COMPRESSED = {
    "m": "monthly", "b": "biweekly", "w": "weekly",
    "v": "vanilla", "h": "hardcore", "s": "softcore",
    "p": "pve", "r": "roleplay", "c": "creative", "e": "minigame", "d": "training",
    "i": "battlefield", "j": "broyale", "k": "builds", "t": "tut", "q": "premium",
    "u": "primitive", "x": "nexuszone", "g": "gamemode",
    "z": "modded", "o": "oxide", "y": "carbon",
}
WIPE_SCHEDULES = ("monthly", "biweekly", "weekly")
DIFFICULTIES = ("vanilla", "hardcore", "softcore")
REGIONS = ("NA", "SA", "EU", "WA", "EA", "OC", "AF")
_KNOWN = set(COMPRESSED.values())
_NUM = re.compile(r"^(mp|cp|qp|v|cs|ts|sc|born)(\d+)$")
_OFFICIAL_NAME = re.compile(r"^\W*(\[[^\]]*\]\s*)?facepunch\b", re.I)


@dataclass
class RustTags:
    raw: list[str] = field(default_factory=list)     # the keywords as sent
    labels: list[str] = field(default_factory=list)  # browser tags, written out (weekly, oxide, ...)
    tags: list[str] = field(default_factory=list)    # what is stored: labels, region, gm:<mode>
    max_players: int | None = None
    players: int | None = None
    queue: int | None = None
    born: dt.datetime | None = None        # last wipe
    protocol: int | None = None
    team_limit: int | None = None
    build: int | None = None
    game_mode: str | None = None
    wipe_schedule: str | None = None
    difficulty: str | None = None
    region: str | None = None
    framework: str | None = None           # oxide / carbon
    secure: bool | None = None             # TPM and Secure Boot required of every player; None: not sent
    modded: bool = False
    pve: bool = False
    restarting: bool = False
    official: bool = False
    # fields the DayZ tags have; always empty for Rust
    perspective: str | None = None
    battleye: bool | None = None
    private_hive: bool | None = None
    shard: str | None = None
    time_accel: float | None = None
    night_accel: float | None = None
    game_time: str | None = None


def parse(raw: str | None, name: str | None = None) -> RustTags:
    t = RustTags(raw=[x.strip() for x in (raw or "").split(",") if x.strip()])
    labels: list[str] = []
    for tok in t.raw:
        if tok.startswith("^"):
            labels += [COMPRESSED[c] for c in re.findall(r"\^(.)", tok) if c in COMPRESSED]
            continue
        m = _NUM.match(tok)
        if m:
            key, val = m.group(1), int(m.group(2))
            if key == "mp":
                t.max_players = val
            elif key == "cp":
                t.players = val
            elif key == "qp":
                t.queue = val
            elif key == "v":
                t.protocol = val
            elif key == "ts" and val <= 9999:
                t.team_limit = val
            elif key == "sc":
                t.secure = bool(val & 1)
            elif key == "cs":
                t.build = val
            elif key == "born" and 1_300_000_000 < val < 4_000_000_000:
                t.born = dt.datetime.fromtimestamp(val, dt.timezone.utc)
            continue
        if tok.startswith("gm") and len(tok) > 2:
            t.game_mode = tok[2:].lower()
        elif tok == "strst":
            t.restarting = True
        elif tok.upper() in REGIONS:
            t.region = tok.upper()
        elif tok.lower() in _KNOWN:
            labels.append(tok.lower())
        elif tok.lower() == "official":
            t.official = True
    t.labels = list(dict.fromkeys(labels))
    for lab in t.labels:
        if lab in WIPE_SCHEDULES and not t.wipe_schedule:
            t.wipe_schedule = lab
        elif lab in DIFFICULTIES and not t.difficulty:
            t.difficulty = lab
        elif lab in ("oxide", "carbon") and not t.framework:
            t.framework = lab
    t.modded = bool({"modded", "oxide", "carbon"} & set(t.labels))
    t.pve = "pve" in t.labels
    t.official = t.official or bool(name and _OFFICIAL_NAME.search(name))
    t.tags = t.labels + ([t.region] if t.region else []) + ([f"gm:{t.game_mode}"] if t.game_mode else []) \
        + ([f"team:{t.team_limit}"] if t.team_limit is not None else []) \
        + (["secure"] if t.secure else [])
    return t
