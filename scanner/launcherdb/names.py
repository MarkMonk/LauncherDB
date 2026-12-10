"""Details servers put in their names: Discord invites and wipe dates.

Discord: "discord.gg/abc", "discord.com/invite/abc", "dsc.gg/abc" (case kept: invite codes
are case-sensitive). Servers sharing an invite are usually run by the same community.

Wipes: a wipe word ("wipe", "wiped", Russian "вайп") with a date next to it, such as
"WIPE 05.12", "Wiped 5/12/26", "wipe 2026-12-05", "Fresh wipe 5th Dec" or "ВАЙП 05.12".
Day and month written with a slash can be either order; the reading that lands in the
plausible window (90 days back to 30 days ahead) wins, and the recent past beats the future.
Names that only say "fresh wipe" / "just wiped" (no date) are flagged as a claim, and the
scanner records the day it first saw the claim.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

# Bump when parsing changes, so stored names are re-read once at the next start-up.
PARSER_VERSION = "2"

_DISCORD = re.compile(
    r"(?:discord(?:app)?\s*[.\s]\s*(?:gg|com\s*/\s*invite)|dsc\s*\.\s*gg)\s*/\s*([A-Za-z0-9-]{2,32})",
    re.I,
)
_WIPE_WORD = re.compile(r"wipe[ds]?\b|wipe(?=\d)|вайп", re.I)
_FRESH = re.compile(r"fresh\s*-?\s*wipe|just\s*wiped|new\s*wipe|wiped\s*today|свежий\s*вайп|новый\s*вайп", re.I)

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_ISO = re.compile(r"(?<!\d)(20\d\d)[-./](\d{1,2})[-./](\d{1,2})(?!\d)")
_NUM = re.compile(r"(?<![\d.:/-])(\d{1,2})([./-])(\d{1,2})(?:\2(\d{4}|\d{2}))?(?![\d:])")
_DAY_MON = re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s*" + _MON, re.I)
_MON_DAY = re.compile(_MON + r"\s*(\d{1,2})(?:st|nd|rd|th)?(?!\d)", re.I)

BACK_DAYS = 90
AHEAD_DAYS = 30
NEAR = 16  # characters between the wipe word and its date


@dataclass(frozen=True)
class NameInfo:
    discord: str | None = None       # e.g. "discord.gg/AbC12"
    wipe_date: dt.date | None = None
    fresh_claim: bool = False        # says "fresh wipe" without a date
    wipe_source: str = "dated"       # 'dated' (date in the name) or 'born' (Rust's wipe time tag)


def discord(name: str) -> str | None:
    m = _DISCORD.search(name or "")
    if not m:
        return None
    host = "dsc.gg" if m.group(0).lower().startswith("dsc") else "discord.gg"
    return f"{host}/{m.group(1)}"


def _valid(year: int, month: int, day: int) -> dt.date | None:
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def _pick(candidates: list[dt.date], today: dt.date) -> dt.date | None:
    ok = [d for d in candidates if today - dt.timedelta(days=BACK_DAYS) <= d <= today + dt.timedelta(days=AHEAD_DAYS)]
    past = [d for d in ok if d <= today + dt.timedelta(days=1)]
    if past:
        return max(past)
    return min(ok) if ok else None


def _years(year: int | None, today: dt.date) -> list[int]:
    if year is None:
        return [today.year, today.year - 1, today.year + 1]
    return [year + 2000 if year < 100 else year]


def _dates_in(text: str, today: dt.date) -> list[tuple[int, dt.date]]:
    """(position, date) for every date-looking thing in `text`."""
    found = []
    for m in _ISO.finditer(text):
        d = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d and (d := _pick([d], today)):
            found.append((m.start(), d))
    for m in _NUM.finditer(text):
        a, sep, b, y = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
        cands = []
        for year in _years(int(y) if y else None, today):
            cands.append(_valid(year, b, a))           # day.month (most of the world)
            if sep == "/":
                cands.append(_valid(year, a, b))       # month/day (US)
        d = _pick([c for c in cands if c], today)
        if d:
            found.append((m.start(), d))
    for rx, day_first in ((_DAY_MON, True), (_MON_DAY, False)):
        for m in rx.finditer(text):
            day, mon = (m.group(1), m.group(2)) if day_first else (m.group(2), m.group(1))
            cands = [_valid(y, _MONTHS[mon[:3].lower()], int(day)) for y in _years(None, today)]
            d = _pick([c for c in cands if c], today)
            if d:
                found.append((m.start(), d))
    return found


def wipe_date(name: str, today: dt.date) -> dt.date | None:
    name = name or ""
    best = None
    for w in _WIPE_WORD.finditer(name):
        lo = max(0, w.start() - NEAR)
        window = name[lo:w.end() + NEAR]
        for pos, d in _dates_in(window, today):
            dist = abs(lo + pos - w.end()) if lo + pos >= w.start() else w.start() - (lo + pos)
            if best is None or dist < best[0]:
                best = (dist, d)
    return best[1] if best else None


def parse(name: str, today: dt.date) -> NameInfo:
    wd = wipe_date(name, today)
    return NameInfo(discord=discord(name), wipe_date=wd,
                    fresh_claim=wd is None and bool(_FRESH.search(name or "")))
