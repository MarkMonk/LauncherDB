"""Project Zomboid servers: tags from the A2S keywords, settings from A2S_RULES.

Looked at with a one-off probe on 18 Dec 2026 (probe.py): Steam listed 17,000+ servers, nearly
all of them friends' games, tagged "hidden" (not in the public browser) and/or "hosted" (run
from a player's own game, 4-8 slots). Only about 270 had 5+ players. We follow public dedicated
servers only: listings tagged hidden or hosted are left out before anything is queried
(keep_listing), which keeps the game to a few thousand servers.

A2S_INFO keywords (every check), semicolon-separated, e.g. ";modded;closed;pvp;VERSION:42.23.0":
  hidden / hosted   left out (see above)
  modded / vanilla  Workshop mods or not
  pvp               PvP on (absent: off)
  closed            whitelist only
  VERSION:<build>   the real build (A2S's version field always says 1.0.0.0)
A2S_RULES (daily full scan), long values split over keys "name:i/n":
  modCount, mods (internal mod names, ";"-separated; not Workshop IDs), open, public, pvp,
  version, lastWipe (Unix time of the last wipe), description (with <RGB:..>, <LINE> markup).
Everything from the rules is kept in servers.settings (description cleaned of markup); the last
wipe goes to servers.wiped_at / wipe_date, Discord links in the description to servers.discord.

servers.tags (all from the keywords, so every check keeps them current): build:<x.y.z>,
b<major> (b41 / b42), pvp or pve, modded or vanilla, whitelist. The mod count and names stay in
settings (modCount, mods). No official servers exist.
"""
from __future__ import annotations

import hashlib

import datetime as dt
import re
from dataclasses import dataclass, field

from . import names

LEFT_OUT = ("hidden", "hosted")
_PART = re.compile(r"^(.*):(\d+)/(\d+)$")
_MARKUP = re.compile(r"<(?:RGB|SIZE|IMAGE|CENTRE|LEFT|RIGHT|H1|H2|TEXT|INDENT|PUSHRGB|POPRGB)[^>]*>|<SPACE>", re.I)
_BUILD = re.compile(r"^\d+(?:\.\d+){0,3}(?:-[\w.]+)?$")


def keywords(raw: str | None) -> list[str]:
    return [t.strip() for t in (raw or "").split(";") if t.strip()]


def keep_listing(gametype: str | None) -> bool:
    """False for friends' games (hidden from the browser, or run from a player's own game)."""
    toks = {t.lower() for t in keywords(gametype)}
    return not toks.intersection(LEFT_OUT)


def build_of(raw: str | None) -> str | None:
    for t in keywords(raw):
        if t.upper().startswith("VERSION:"):
            v = t.split(":", 1)[1].strip()
            return v if _BUILD.match(v) else None
    return None


def clean(text: str) -> str:
    text = re.sub(r"<LINE>", "\n", text, flags=re.I)
    text = _MARKUP.sub(" ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def decode(raw: list[tuple[bytes, bytes]]) -> dict[str, str]:
    """A2S_RULES as one dict: 'description:1/3' .. '3/3' joined into 'description' (and so on)."""
    plain: dict[str, str] = {}
    parts: dict[str, dict[int, str]] = {}
    for k, v in raw:
        key = k.decode("utf-8", "replace").strip()
        val = v.decode("utf-8", "replace")
        if not key:
            continue
        m = _PART.match(key)
        if m:
            parts.setdefault(m.group(1), {})[int(m.group(2))] = val
        else:
            plain[key] = val.strip()
    for key, ps in parts.items():
        joined = "".join(ps[i] for i in sorted(ps))
        if joined.strip() or not plain.get(key):
            plain[key] = joined.strip()
    if plain.get("description"):
        plain["description"] = clean(plain["description"])
    return plain


@dataclass
class PzTags:
    settings: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    build: str | None = None
    pvp: bool | None = None
    modded: bool | None = None
    whitelist: bool | None = None
    mod_names: list[str] = field(default_factory=list)
    mod_count: int | None = None
    discord: str | None = None
    born: dt.datetime | None = None   # last wipe, from the rules (lastWipe)
    # core fields every game's tags have
    official: bool | None = False
    queue: int | None = None
    perspective: str | None = None
    battleye: bool | None = None
    private_hive: bool | None = None
    shard: str | None = None
    time_accel: float | None = None
    night_accel: float | None = None
    game_time: str | None = None


def _flag(v: str | None) -> bool | None:
    if v is None or v == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def parse(settings: dict[str, str] | None, raw: str | None, name: str | None) -> PzTags:
    settings = dict(settings or {})
    toks = {t.lower() for t in keywords(raw)}
    t = PzTags(settings=settings)
    t.build = build_of(raw) or (settings.get("version") or None)
    if toks:
        t.pvp = "pvp" in toks
        t.modded = True if "modded" in toks else False if "vanilla" in toks else None
        t.whitelist = "closed" in toks
    if settings:
        if t.pvp is None:
            t.pvp = _flag(settings.get("pvp"))
        if t.whitelist is None and _flag(settings.get("open")) is not None:
            t.whitelist = not _flag(settings.get("open"))
        mods = [m.strip() for m in (settings.get("mods") or "").split(";") if m.strip()]
        t.mod_names = mods
        mc = settings.get("modCount")
        t.mod_count = int(mc) if mc and mc.isdigit() else (len(mods) or None)
        if t.modded is None and t.mod_count is not None:
            t.modded = t.mod_count > 0
        lw = settings.get("lastWipe")
        if lw and lw.isdigit() and 1_000_000_000 < int(lw) < 4_000_000_000:
            t.born = dt.datetime.fromtimestamp(int(lw), dt.timezone.utc)
    t.discord = names.discord(name or "") or names.discord(settings.get("description") or "")
    tags = []
    if t.build:
        tags.append(f"build:{t.build}")
        tags.append(f"b{t.build.split('.', 1)[0]}")
    if t.pvp is not None:
        tags.append("pvp" if t.pvp else "pve")
    if t.modded is not None:
        tags.append("modded" if t.modded else "vanilla")
    if t.whitelist:
        tags.append("whitelist")
    t.tags = tags
    return t


def clean_mod(name: str) -> str:
    """Build 42 servers write mod IDs as '\\damnlib' (B42 ini format), older ones as 'damnlib':
    the same mod, so the leading backslashes go."""
    return name.strip().lstrip("\\").strip()


def mod_key(name: str) -> int:
    """A stable number for an internal mod name. Servers report internal names, not Workshop
    IDs, so the mod history (server_mods, keyed by number) stores this; the name itself goes in
    mods.name_on_servers. 12 digits, under db.MAX_WORKSHOP_ID; collisions are negligible."""
    h = int.from_bytes(hashlib.blake2b(clean_mod(name).lower().encode(), digest_size=8).digest(), "big")
    return h % (10**12 - 1) + 1


def mod_list(settings: dict | None) -> list[tuple[int, str]] | None:
    """A server's mods for the mod history, from A2S_RULES (daily full scan). None when the
    rules weren't read (light checks) or the list is missing although mods are counted."""
    if not settings:
        return None
    names = [clean_mod(m) for m in (settings.get("mods") or "").split(";") if clean_mod(m)]
    if not names and (settings.get("modCount") or "0") != "0":
        return None
    seen, out = set(), []
    for n in names:
        k = mod_key(n)
        if k not in seen:
            seen.add(k)
            out.append((k, n))
    return out
