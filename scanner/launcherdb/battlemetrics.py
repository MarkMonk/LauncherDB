"""History backfill from BattleMetrics, for servers our own checks trust.

BattleMetrics keeps per-server history we started too late to collect: player counts
(hourly for 30 days, daily for 90 days: the API refuses older starts) and downtime (daily, 90 days here). It also
says when it first saw each server, which is good evidence of age.

Only servers that are visible (not farms, fake networks or excluded names), score at
least BM_MIN_TRUST and had players in the last 3 days are imported: BattleMetrics
queries servers much as we do, so a server that inflates its count looks inflated there
too. Matching uses BattleMetrics' DayZ list sorted by players (100 a page), on IP plus
game or query port. Each server is imported once (bm_backfilled_at); our own checks
cover it from then on.

The data is for our own gap-filling and checks. Check BattleMetrics' terms before
showing any of it on the public site.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

import httpx

from . import config

log = logging.getLogger(__name__)
BASE = "https://api.battlemetrics.com"

# (metric, path, resolution in minutes, days back)
SERIES = [
    ("players", "player-count-history", 60, 30),
    ("players", "player-count-history", 1440, 90),   # "Start may not be more than 90 days ago"
    ("downtime", "relationships/downtime", 1440, 90),
]


class AuthNeeded(Exception):
    pass


class Rejected(Exception):
    """HTTP 400: BattleMetrics didn't accept the parameters (e.g. a range it won't serve)."""


class _Client:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.gap = 60.0 / max(1, config.BM_PER_MINUTE)
        self.last = 0.0
        self.requests = 0
        self.headers = {"Accept": "application/json"}
        if config.BM_TOKEN:
            self.headers["Authorization"] = f"Bearer {config.BM_TOKEN}"

    async def get(self, url: str, params: dict | None = None) -> dict:
        loop = asyncio.get_running_loop()
        for attempt in range(4):
            wait = self.last + self.gap - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last = loop.time()
            self.requests += 1
            try:
                r = await self.client.get(url if url.startswith("http") else BASE + url,
                                          params=params, headers=self.headers, timeout=60)
            except httpx.TransportError as e:   # timeouts and dropped connections: wait and retry
                log.info("BattleMetrics: %s, retrying", type(e).__name__)
                await asyncio.sleep(10 * (attempt + 1))
                continue
            if r.status_code == 429:
                delay = float(r.headers.get("Retry-After") or 60)
                log.warning("BattleMetrics rate limit: waiting %.0f s", delay)
                await asyncio.sleep(min(delay, 300))
                continue
            if r.status_code in (401, 403):
                raise AuthNeeded(f"HTTP {r.status_code}")
            if r.status_code == 400:
                raise Rejected(r.text[:300])
            if r.status_code >= 500:
                await asyncio.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"BattleMetrics kept failing for {url}")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(v) -> dt.datetime | None:
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_points(payload: dict) -> list[tuple[dt.datetime, float | None, float | None, float | None]]:
    """(time, value, min, max) from a JSON:API dataPoint list (or [time, value] pairs)."""
    out = []
    for p in payload.get("data") or []:
        if isinstance(p, dict):
            a = p.get("attributes") or {}
            t = _ts(a.get("timestamp"))
            val, lo, hi = a.get("value"), a.get("min"), a.get("max")
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            t, val, lo, hi = _ts(p[0]), p[1], None, None
        else:
            continue
        if t is not None:
            out.append((t, val, lo, hi))
    return out


def candidates(conn) -> dict[tuple[str, int], tuple[int, int]]:
    """(ip, port) -> (server_id, players) for trusted busy servers not yet imported; both ports."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.id, host(s.ip), s.query_port, s.game_port, max(sn.players_peak) AS peak
            FROM servers s JOIN server_snapshots sn ON sn.server_id = s.id
            WHERE s.excluded IS NULL AND s.override IS DISTINCT FROM 'fake'
              AND coalesce(s.trust_score, 0) >= %s AND s.bm_backfilled_at IS NULL
              AND s.main_server_id IS NULL
              AND sn.date >= current_date - 3
            GROUP BY s.id HAVING max(sn.players_peak) > 0
            """,
            (config.BM_MIN_TRUST,),
        )
        out = {}
        for sid, ip, qp, gp, peak in cur.fetchall():
            out[(ip, qp)] = (sid, peak)
            if gp:
                out.setdefault((ip, gp), (sid, peak))
        return out


async def match(bm: _Client, wanted: dict) -> dict[int, dict]:
    """server_id -> BattleMetrics server attributes (plus id), from the DayZ list by players."""
    found: dict[int, dict] = {}
    data = await bm.get("/servers", {"filter[game]": "dayz", "page[size]": "100", "sort": "-players"})
    for page in range(config.BM_LIST_PAGES):
        rows = data.get("data") or []
        for srv in rows:
            a = srv.get("attributes") or {}
            ip = a.get("ip")
            for port in (a.get("portQuery"), (a.get("details") or {}).get("portQuery"), a.get("port")):
                hit = wanted.get((ip, port)) if port else None
                if hit and hit[0] not in found:
                    found[hit[0]] = {"id": srv.get("id"), **a}
                    break
        nxt = (data.get("links") or {}).get("next")
        if not rows or not nxt or all((r.get("attributes") or {}).get("players", 0) == 0 for r in rows):
            break
        data = await bm.get(nxt)
    return found


def _store(conn, sid: int, metric: str, res: int, points) -> int:
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO bm_history (server_id, metric, resolution, at, value, min_value, max_value)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (server_id, metric, resolution, at) DO UPDATE SET
                   value = EXCLUDED.value, min_value = EXCLUDED.min_value, max_value = EXCLUDED.max_value""",
            [(sid, metric, res, t, v, lo, hi) for t, v, lo, hi in points],
        )
    return len(points)


async def backfill(conn, client: httpx.AsyncClient, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    stats = {"candidates": 0, "matched": 0, "imported": 0, "points": 0, "requests": 0, "auth_needed": False}
    if not config.BM_ENABLED:
        return stats
    wanted = candidates(conn)
    stats["candidates"] = len({v[0] for v in wanted.values()})
    if not wanted:
        return stats
    bm = _Client(client)
    try:
        found = await match(bm, wanted)
    except AuthNeeded as e:
        log.warning("BattleMetrics refused the server list (%s); set BM_TOKEN", e)
        stats["auth_needed"] = True
        return stats
    stats["matched"] = len(found)
    peaks = {v[0]: v[1] for v in wanted.values()}
    with conn.cursor() as cur:
        cur.executemany("UPDATE servers SET bm_id = %s, bm_first_seen = %s, bm_rank = %s WHERE id = %s",
                        [(a["id"], _ts(a.get("createdAt")), a.get("rank"), sid) for sid, a in found.items()])
    conn.commit()
    log.info("BattleMetrics: %d of %d trusted busy servers matched", len(found), stats["candidates"])

    order = sorted(found, key=lambda sid: -peaks.get(sid, 0))[:config.BM_MAX_SERVERS]
    # Days each series is asked for. A range BattleMetrics rejects is halved (down to a
    # quarter) and the working length kept for the rest of the run.
    days_for = {(m, p, r): d for m, p, r, d in SERIES}
    dropped: set = set()
    for i, sid in enumerate(order):
        bm_id = found[sid]["id"]
        try:
            stored_any = False
            for metric, path, res, days0 in SERIES:
                key = (metric, path, res)
                while key not in dropped:
                    days = days_for[key]
                    params = {"start": _iso(now - dt.timedelta(days=days)), "stop": _iso(now),
                              "resolution": str(res)}
                    try:
                        payload = await bm.get(f"/servers/{bm_id}/{path}", params)
                    except Rejected as e:
                        shorter = days // 2
                        if shorter < max(1, days0 // 4):
                            dropped.add(key)
                            log.warning("BattleMetrics rejects %s at %d-minute resolution even for %d "
                                        "days; skipping it: %s", path, res, days, e)
                        else:
                            days_for[key] = shorter
                            log.warning("BattleMetrics rejected %s for %d days at %d-minute resolution "
                                        "(%s); trying %d days", path, days, res, e, shorter)
                        continue
                    stats["points"] += _store(conn, sid, metric, res, parse_points(payload))
                    stored_any = True
                    break
            if not stored_any:
                conn.rollback()
                continue
            with conn.cursor() as cur:
                cur.execute("UPDATE servers SET bm_backfilled_at = %s WHERE id = %s", (now, sid))
            conn.commit()
            stats["imported"] += 1
        except AuthNeeded as e:
            conn.rollback()
            log.warning("BattleMetrics refused history requests (%s); IDs and first-seen dates are "
                        "stored, history needs BM_TOKEN", e)
            stats["auth_needed"] = True
            break
        except Exception:  # noqa: BLE001 - one server must not stop the rest
            conn.rollback()
            log.exception("BattleMetrics history failed for server %s (BM %s)", sid, bm_id)
        if i and i % 200 == 0:
            log.info("BattleMetrics: %d / %d servers imported", i, len(order))
    stats["requests"] = bm.requests
    stats["days_used"] = {f"{m}/{r}": d for (m, _p, r), d in days_for.items() if (m, _p, r) not in dropped}
    stats["skipped_series"] = sorted(f"{m}/{r}" for m, _p, r in dropped)
    return stats
