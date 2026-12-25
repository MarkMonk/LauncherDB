"""Discord communities behind the invite links in server names.

Many servers put an invite in their name ("discord.gg/abc", "discord.com/invite/abc", or a
"dsc.gg/abc" short link). Discord's public invite lookup gives the community's name and its
approximate member and online counts: a hard-to-fake sign of a real, active community.

    GET https://discord.com/api/v10/invites/{code}?with_counts=true   (no login; rate-limited)

dsc.gg is a separate short-link service: its link is followed once (no redirect) to find the real
invite code. Runs with the history imports (every 4 hours), at most MAX_PER_RUN lookups a run,
DELAY seconds apart, busiest servers first; a Discord 429 is waited out once (if short), otherwise
the run stops. Communities are refreshed every REFRESH_DAYS, dead invites every DEAD_DAYS.

discord_invites holds the latest reading for each link; discord_history keeps every reading, once per
community per day, for growth over time. LAUNCHERDB_DISCORD sums it up after each run.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re

import httpx

log = logging.getLogger(__name__)

API = "https://discord.com/api/v10/invites/{code}"
MAX_PER_RUN = 300
DELAY = 1.5            # seconds between Discord calls
REFRESH_DAYS = 3
DEAD_DAYS = 14
RETRY_DAYS = 1         # after an error or an unresolvable short link
MAX_WAIT = 60          # longest 429 wait before giving up this run
UA = "LauncherDB (https://api.gamehubdb.io, 1.0)"

_CODE = re.compile(r"(?:discord(?:app)?\.(?:gg|com/invite))/([A-Za-z0-9-]{2,32})", re.I)

DUE_SQL = """
SELECT s.discord
FROM servers s LEFT JOIN discord_invites d ON d.link = s.discord
WHERE s.discord IS NOT NULL AND s.excluded IS NULL
  AND s.last_seen > %(now)s - interval '7 days'
  AND (d.link IS NULL
       OR (d.status = 'ok' AND d.checked_at < %(now)s - make_interval(days => %(refresh)s))
       OR (d.status = 'invalid' AND d.checked_at < %(now)s - make_interval(days => %(dead)s))
       OR (d.status IN ('error', 'unresolved') AND d.checked_at < %(now)s - make_interval(days => %(retry)s)))
GROUP BY s.discord
ORDER BY max(s.last_populated) DESC NULLS LAST
LIMIT %(max)s
"""


def code_of(link: str | None) -> str | None:
    """The Discord invite code in a discord.gg / discord.com/invite link, else None."""
    m = _CODE.search(link or "")
    return m.group(1) if m else None


def _due(conn, now: dt.datetime) -> list[str]:
    """Invite links to look up now, busiest servers first."""
    with conn.cursor() as cur:
        cur.execute(DUE_SQL, {"now": now, "refresh": REFRESH_DAYS, "dead": DEAD_DAYS, "retry": RETRY_DAYS,
                              "max": MAX_PER_RUN})
        return [r[0] for r in cur.fetchall()]


def _save(conn, link: str, now: dt.datetime, status: str, code: str | None = None, data: dict | None = None):
    g = (data or {}).get("guild") or {}
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO discord_invites (link, code, guild_id, guild_name, members, online, status, checked_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (link) DO UPDATE SET
                 code = coalesce(EXCLUDED.code, discord_invites.code),
                 guild_id = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.guild_id ELSE discord_invites.guild_id END,
                 guild_name = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.guild_name ELSE discord_invites.guild_name END,
                 members = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.members ELSE discord_invites.members END,
                 online = CASE WHEN EXCLUDED.status = 'ok' THEN EXCLUDED.online ELSE discord_invites.online END,
                 status = EXCLUDED.status, checked_at = EXCLUDED.checked_at""",
            (link, code, g.get("id"), (g.get("name") or None) and g["name"][:100],
             (data or {}).get("approximate_member_count"), (data or {}).get("approximate_presence_count"),
             status, now))
        members = (data or {}).get("approximate_member_count")
        if status == "ok" and g.get("id") and members is not None:
            cur.execute(
                """INSERT INTO discord_history (guild_id, date, members, online, checked_at)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (guild_id, date) DO UPDATE SET members = EXCLUDED.members,
                     online = EXCLUDED.online, checked_at = EXCLUDED.checked_at""",
                (g["id"], now.astimezone(dt.timezone.utc).date(), members, data.get("approximate_presence_count"), now))
    conn.commit()


async def _resolve_short(client: httpx.AsyncClient, link: str) -> str | None:
    """Follow a dsc.gg link once to the discord.gg invite it points at."""
    path = link.split("/", 1)[1] if "/" in link else ""
    if not path:
        return None
    r = await client.get(f"https://dsc.gg/{path}", follow_redirects=False, timeout=15)
    return code_of(r.headers.get("location", "")) if r.is_redirect else None


async def backfill(conn, client: httpx.AsyncClient, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    links = _due(conn, now)
    out = {"due": len(links), "ok": 0, "invalid": 0, "unresolved": 0, "errors": 0, "stopped": None}
    for i, link in enumerate(links):
        try:
            code = code_of(link)
            if code is None and link.lower().startswith("dsc.gg"):
                code = await _resolve_short(client, link)
            if code is None:
                _save(conn, link, now, "unresolved")
                out["unresolved"] += 1
                continue
            if i:
                await asyncio.sleep(DELAY)
            for attempt in (1, 2):
                r = await client.get(API.format(code=code), params={"with_counts": "true"},
                                     headers={"User-Agent": UA}, timeout=15)
                if r.status_code != 429 or attempt == 2:
                    break
                wait = float((r.json() if r.content else {}).get("retry_after") or r.headers.get("retry-after") or 5)
                if wait > MAX_WAIT:
                    break
                log.warning("Discord rate limit: waiting %.0f s", wait)
                await asyncio.sleep(wait + 1)
            if r.status_code == 429:
                out["stopped"] = "rate limited"
                break
            if r.status_code == 404:
                _save(conn, link, now, "invalid", code)
                out["invalid"] += 1
            elif r.status_code == 200:
                _save(conn, link, now, "ok", code, r.json())
                out["ok"] += 1
            else:
                _save(conn, link, now, "error", code)
                out["errors"] += 1
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Discord lookup for %s failed: %s", link, e)
            conn.rollback()
            _save(conn, link, now, "error")
            out["errors"] += 1
    try:
        log.info("LAUNCHERDB_DISCORD %s", json.dumps(history_summary(conn), separators=(",", ":")))
    except Exception:
        conn.rollback()
        log.exception("Discord history summary failed")
    return out


def history_summary(conn) -> dict:
    """How much history there is, and how communities changed between their first and last reading."""
    with conn.cursor() as cur:
        cur.execute("""
            WITH g AS (SELECT guild_id, count(*) AS n,
                              (array_agg(members ORDER BY date))[1] AS first,
                              (array_agg(members ORDER BY date DESC))[1] AS last
                       FROM discord_history GROUP BY guild_id)
            SELECT count(*), coalesce(sum(n), 0)::int, count(*) FILTER (WHERE n > 1),
                   count(*) FILTER (WHERE last > first), count(*) FILTER (WHERE last < first),
                   (SELECT min(date)::text FROM discord_history), (SELECT max(date)::text FROM discord_history)
            FROM g""")
        r = cur.fetchone()
    return dict(zip(("communities", "readings", "with_history", "grew", "shrank", "from", "to"), r))


def pending(conn) -> bool:
    return bool(_due(conn, dt.datetime.now(dt.timezone.utc)))
