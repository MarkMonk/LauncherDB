"""Past update dates for the most-used mods, from their Workshop change-note pages.

The Workshop API only gives a mod's latest update time, so mod_updates starts on the day
we began. Each mod's public change-note page lists every update (10 a page, newest
first), so the top mods by servers using them get their full update history once
(mods.changelog_fetched_at); daily scans record new updates from then on.

Dates come from each entry's anchor id, which is the update's Unix time. If a page has
no such ids, the "Update: 13 Oct, 2022 @ 6:26am" headlines are read instead, asked for
in UTC and English. Only dates are kept, not the note text.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import re

import httpx

from . import config

log = logging.getLogger(__name__)
URL = "https://steamcommunity.com/sharedfiles/filedetails/changelog/{id}"
COOKIE = "timezoneOffset=0,0; Steam_Language=english"   # dates in UTC, English month names

_ID = re.compile(r'<p\s+id="(\d{9,11})"')
_TOTAL = re.compile(r"Showing\s+[\d,]+\s*-\s*[\d,]+\s+of\s+([\d,]+)\s+entries", re.I)
_HEAD = re.compile(r"Update:\s*([^<]+?)\s*<", re.I)
MAX_REFUSALS = 4     # refusals in a row before the run stops (done mods are kept)
BACKOFF = 600        # seconds to wait after a refusal (Steam's cool-down is several minutes)
MAX_DELAY = 120.0
_FORMATS = ["%d %b, %Y @ %I:%M%p", "%b %d, %Y @ %I:%M%p", "%d %b @ %I:%M%p", "%b %d @ %I:%M%p"]


def _headline_date(text: str, now: dt.datetime) -> dt.datetime | None:
    text = " ".join(text.replace("\xa0", " ").split())
    for fmt in _FORMATS:
        dated = "%Y" in fmt
        try:   # the current year is added before parsing when the headline leaves it out
            t = dt.datetime.strptime(text if dated else f"{now.year} {text}", fmt if dated else f"%Y {fmt}")
        except ValueError:
            continue
        t = t.replace(tzinfo=dt.timezone.utc)
        if not dated and t > now + dt.timedelta(days=1):
            t = t.replace(year=now.year - 1)
        return t
    return None


def parse_page(html: str, now: dt.datetime) -> tuple[list[dt.datetime], int | None]:
    """(update times on this page, total entries Steam reports)."""
    m = _TOTAL.search(html)
    total = int(m.group(1).replace(",", "")) if m else None
    times = [dt.datetime.fromtimestamp(int(x), dt.timezone.utc) for x in _ID.findall(html)]
    if not times:
        times = [t for t in (_headline_date(h, now) for h in _HEAD.findall(html)) if t]
    return times, total


def top_mods(conn, limit: int) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH d AS (SELECT max(date) AS date FROM server_mods),
            top AS (
                SELECT sm.mod_id, count(*) AS servers
                FROM server_mods sm JOIN servers s ON s.id = sm.server_id
                WHERE sm.date = (SELECT date FROM d) AND s.excluded IS NULL
                GROUP BY sm.mod_id ORDER BY count(*) DESC LIMIT %s
            )
            SELECT t.mod_id FROM top t JOIN mods m ON m.workshop_id = t.mod_id
            WHERE m.changelog_fetched_at IS NULL ORDER BY t.servers DESC
            """,
            (limit,),
        )
        # mods that rise into the top later are picked up by later runs
        return [r[0] for r in cur.fetchall()]


def _store(conn, mod_id: int, times: list[dt.datetime], total: int | None) -> int:
    with conn.cursor() as cur:
        n = 0
        for t in times:
            cur.execute(
                """INSERT INTO mod_updates (mod_id, updated_at, source)
                   SELECT %(m)s, %(t)s, 'changelog'
                   WHERE NOT EXISTS (SELECT 1 FROM mod_updates WHERE mod_id = %(m)s
                                     AND updated_at BETWEEN %(t)s - interval '5 minutes'
                                                        AND %(t)s + interval '5 minutes')""",
                {"m": mod_id, "t": t},
            )
            n += cur.rowcount
        cur.execute("UPDATE mods SET changelog_fetched_at = now(), changelog_entries = %s WHERE workshop_id = %s",
                    (total if total is not None else len(times), mod_id))
    conn.commit()
    return n


async def backfill(conn, client: httpx.AsyncClient, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    stats = {"mods": 0, "pages": 0, "dates_added": 0, "unparsed_pages": 0, "stopped": None}
    mods = top_mods(conn, config.CHANGELOG_TOP_MODS) if config.CHANGELOG_TOP_MODS > 0 else []
    delay = config.CHANGELOG_DELAY
    refusals = 0
    for i, mod_id in enumerate(mods):
        times: list[dt.datetime] = []
        total = None
        page = 1
        if stats["pages"] >= config.CHANGELOG_PAGES_PER_RUN:
            stats["stopped"] = "page budget used (resumes next run)"
            break
        while page <= config.CHANGELOG_MAX_PAGES:
            if stats["pages"]:
                await asyncio.sleep(delay)
            r = await client.get(URL.format(id=mod_id), params={"p": page} if page > 1 else None,
                                 headers={"Cookie": COOKIE}, timeout=30, follow_redirects=True)
            stats["pages"] += 1
            if r.status_code == 429 or r.status_code >= 500:
                refusals += 1
                if refusals > MAX_REFUSALS:
                    stats["stopped"] = f"HTTP {r.status_code} on mod {mod_id} (resumes next run)"
                    break
                delay = min(delay * 2, MAX_DELAY)   # Steam is asking us to slow down: back off for good
                log.info("Steam change notes: HTTP %s, waiting %d s, then one page every %.0f s",
                         r.status_code, BACKOFF, delay)
                await asyncio.sleep(BACKOFF)
                continue                            # same page again
            refusals = 0
            if r.status_code != 200:
                break
            got, t = parse_page(r.text, now)
            total = total if total is not None else t
            if not got:
                if t:  # entries exist but nothing parsed: the page layout changed
                    stats["unparsed_pages"] += 1
                break
            times += got
            if total is None or page >= math.ceil(total / 10):
                break
            page += 1
        if stats["stopped"]:
            break
        stats["dates_added"] += _store(conn, mod_id, times, total)
        stats["mods"] += 1
        if i and i % 25 == 0:
            log.info("Steam change notes: %d / %d mods, %d dates", i, len(mods), stats["dates_added"])
        if stats["unparsed_pages"] >= 3 and not stats["dates_added"]:
            stats["stopped"] = "change-note pages could not be read"
            break
    return stats
