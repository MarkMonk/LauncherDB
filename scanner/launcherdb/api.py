"""LauncherDB API: game servers and mods, for websites and launchers.

Every endpoint except /v1/health needs a key (header X-API-Key, or ?key=). Keys are stored
only as SHA-256 hashes (table api_keys, in the public schema, shared by all games):
  free   visible servers, stats, mods and history: what any website or launcher needs
  owner  everything, including trust reasons, hosting, duplicates, BattleMetrics figures,
         hidden servers and key management (/v1/admin/...)
The owner key comes from API_OWNER_KEY in the environment; more keys are made with
POST /v1/admin/keys.

Limits per key: per_minute and per_day (api_keys), counted in memory and saved to
api_usage every minute. Answers carry an ETag; send it back in If-None-Match to get a
304 when nothing changed (the data changes once per check, every 2 hours; SCUM, ARK and
Project Zomboid every 30 minutes, busy DayZ and Rust servers too).

Data comes from server_current (rebuilt after every check), check_totals and the daily
tables of each game's schema (DayZ: public, Rust: rust, 7 Days to Die: sdtd, SCUM: scum,
Project Zomboid: pz).

Answers that contain IPinfo Lite data (country, hosting) carry an "attribution" field: IPinfo
Lite is CC BY-SA 4.0 and needs the credit "IP address data powered by IPinfo". BattleMetrics
data stays owner-only: its terms allow no public or commercial use without written permission.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import APIKeyHeader, APIKeyQuery
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from . import busy, config, gamehub, hosts_month, mod_report, mod_usage, mod_versions, new_maps, owner_api, owner_pages, owners, restarts, scum_master, suspect_counts, updates, uptime, wipe_next

log = logging.getLogger(__name__)

OWNER_KEY_ENV = "API_OWNER_KEY"
CACHE_SECONDS = int(os.environ.get("API_CACHE_SECONDS", "60"))
FREE_MIN_TRUST = int(os.environ.get("API_FREE_MIN_TRUST", "50"))
MAX_LIMIT = 1000

# ---------------------------------------------------------------- database pools

_pools: dict[str, ConnectionPool] = {}


def _pool(game: str) -> ConnectionPool:
    if game not in _pools:
        schema = config.GAMES[game]["schema"]
        _pools[game] = ConnectionPool(
            config.DATABASE_URL, min_size=1, max_size=int(os.environ.get("API_DB_CONNECTIONS", "6")),
            kwargs={"options": f"-c search_path={schema}", "row_factory": dict_row, "autocommit": True},
            open=True, name=f"api-{game}",
        )
    return _pools[game]


class NoData(HTTPException):
    def __init__(self, game: str):
        super().__init__(503, f"No data for {game} yet: its scanner hasn't finished a first scan")


def _rows(game: str, sql: str, params: dict | tuple | None = None) -> list[dict]:
    try:
        with _pool(game).connection() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        raise NoData(game) from None


def _one(game: str, sql: str, params=None) -> dict | None:
    r = _rows(game, sql, params)
    return r[0] if r else None


# ---------------------------------------------------------------- keys and limits

def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "ldb_" + secrets.token_urlsafe(24)


class Key(BaseModel):
    id: int
    name: str
    tier: str
    per_minute: int
    per_day: int


class _Keys:
    """Keys by hash, reloaded every minute; request counting and usage saving."""

    def __init__(self):
        self.by_hash: dict[str, Key] = {}
        self.loaded = 0.0
        self.lock = threading.Lock()
        self.minute: dict[int, deque] = defaultdict(deque)
        self.day: dict[tuple[int, dt.date], int] = {}
        self.pending: dict[tuple[int, dt.date, str], int] = defaultdict(int)

    def load(self, force: bool = False) -> None:
        if not force and time.monotonic() - self.loaded < 60:
            return
        rows = _rows("dayz", """SELECT id, key_hash, name, tier, per_minute, per_day FROM public.api_keys
                                WHERE revoked_at IS NULL""")
        self.by_hash = {r["key_hash"]: Key(**{k: r[k] for k in Key.model_fields}) for r in rows}
        self.loaded = time.monotonic()

    def check(self, key: Key, endpoint: str) -> None:
        now = time.monotonic()
        today = dt.datetime.now(dt.timezone.utc).date()
        with self.lock:
            q = self.minute[key.id]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= key.per_minute:
                raise HTTPException(429, f"Rate limit: {key.per_minute} requests a minute", {"Retry-After": "60"})
            if (key.id, today) not in self.day:
                r = _one("dayz", "SELECT coalesce(sum(requests), 0) AS n FROM public.api_usage "
                                 "WHERE key_id = %s AND date = %s", (key.id, today))
                self.day[(key.id, today)] = int(r["n"]) if r else 0
            if self.day[(key.id, today)] >= key.per_day:
                raise HTTPException(429, f"Daily limit: {key.per_day} requests (resets 00:00 UTC)")
            q.append(now)
            self.day[(key.id, today)] += 1
            self.pending[(key.id, today, endpoint)] += 1

    def flush(self) -> None:
        with self.lock:
            pending, self.pending = self.pending, defaultdict(int)
        if not pending:
            return
        with _pool("dayz").connection() as conn, conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO public.api_usage (key_id, date, endpoint, requests) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (key_id, date, endpoint) DO UPDATE
                   SET requests = public.api_usage.requests + EXCLUDED.requests""",
                [(k, d, e, n) for (k, d, e), n in pending.items()],
            )
            cur.executemany("UPDATE public.api_keys SET last_used_at = now() WHERE id = %s",
                            [(k,) for k in {k for k, _d, _e in pending}])


KEYS = _Keys()


def ensure_owner_key() -> None:
    """Register API_OWNER_KEY (from the environment) as the owner key."""
    key = os.environ.get(OWNER_KEY_ENV, "").strip()
    if not key:
        log.warning("%s is not set: no owner key; free keys only", OWNER_KEY_ENV)
        return
    with _pool("dayz").connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO public.api_keys (key_hash, key_prefix, name, tier, per_minute, per_day)
               VALUES (%s, %s, 'owner (API_OWNER_KEY)', 'owner', 600, 1000000)
               ON CONFLICT (key_hash) DO UPDATE SET tier = 'owner', revoked_at = NULL""",
            (hash_key(key), key[:8]),
        )
        # A changed API_OWNER_KEY replaces the old one: earlier owner keys from the
        # environment stop working (keys made through /v1/admin/keys are left alone).
        cur.execute(
            """UPDATE public.api_keys SET revoked_at = now()
               WHERE name = 'owner (API_OWNER_KEY)' AND key_hash <> %s AND revoked_at IS NULL""",
            (hash_key(key),),
        )
        if cur.rowcount:
            log.info("Revoked %d earlier owner key(s) from %s", cur.rowcount, OWNER_KEY_ENV)


def _route_name(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", request.url.path)


# Declared so /docs shows an "Authorize" button; the values are read below.
_header_key = APIKeyHeader(name="X-API-Key", auto_error=False, description="Your API key")
_query_key = APIKeyQuery(name="key", auto_error=False, description="Your API key (when headers aren't possible)")


def require_key(request: Request, header: str | None = Depends(_header_key),
                query: str | None = Depends(_query_key)) -> Key:
    raw = header or query
    if not raw:
        raise HTTPException(401, "API key needed: send it in the X-API-Key header")
    KEYS.load()
    key = KEYS.by_hash.get(hash_key(raw.strip()))
    if key is None:
        KEYS.load(force=True)        # a key made in the last minute
        key = KEYS.by_hash.get(hash_key(raw.strip()))
    if key is None:
        raise HTTPException(401, "Unknown or revoked API key")
    KEYS.check(key, _route_name(request))
    request.state.key = key
    return key


def require_owner(key: Key = Depends(require_key)) -> Key:
    if key.tier != "owner":
        raise HTTPException(403, "Owner key needed")
    return key


def _game(game: str) -> str:
    g = game.lower()
    if g not in config.GAMES:
        raise HTTPException(404, f"Unknown game {game!r}; games: {', '.join(config.GAMES)}")
    return g


# ---------------------------------------------------------------- answers, caching, ETags

_cache: dict[str, tuple[float, bytes]] = {}
_cache_lock = threading.Lock()


def _json_default(v: Any):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return str(v)


def _etag_matches(request: Request, etag: str) -> bool:
    """If-None-Match matches, also as a weak ETag (Cloudflare marks ETags weak when it compresses)."""
    sent = request.headers.get("if-none-match") or ""
    return any(t.strip().removeprefix("W/") == etag for t in sent.split(","))


def answer(request: Request, build, *, cache: bool = True) -> Response:
    """JSON answer with an ETag; 304 when the client already has it. Cached CACHE_SECONDS."""
    key: Key = request.state.key
    ck = f"{key.tier}|{request.url.path}|{sorted(request.query_params.multi_items())}"
    body = None
    if cache:
        with _cache_lock:
            hit = _cache.get(ck)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                body = hit[1]
    if body is None:
        body = json.dumps(build(), default=_json_default, separators=(",", ":")).encode()
        if cache:
            with _cache_lock:
                if len(_cache) > 5000:
                    _cache.clear()
                _cache[ck] = (time.monotonic(), body)
    etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": f"private, max-age={CACHE_SECONDS}"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


# ---------------------------------------------------------------- server rows

def _hhmm(minutes: int | None) -> str | None:
    return None if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"


def server_out(r: dict, now: dt.datetime) -> dict:
    nxt = None
    if r.get("restart_every_min") and r.get("restart_at_min") is not None:
        nxt = restarts.next_restart(r["restart_every_min"], r["restart_at_min"], now)
    return {
        "id": r["server_id"],
        "name": r["name"],
        "address": f"{r['ip']}:{r['game_port'] or r['query_port']}",
        "ip": str(r["ip"]),
        "game_port": r["game_port"],
        "query_port": r["query_port"],
        "map": r["map"],
        "online": r["online"],
        "players": r["players"],
        "max_players": r["max_players"],
        "queue": r["queue"],
        "official": r["official"],
        "modded": r["modded"],
        "perspective": r["perspective"],
        "password": r["password"],
        "country": r["country"],
        "version": r["version"],
        "tags": r["tags"] or [],
        "trust_score": r["trust_score"],
        "mods": r["mods"],
        "wipe": {"date": r["wipe_date"], "at": r["wiped_at"],
                 # Rust, estimated; only the kinds that proved right (wipe_next.SHOWN)
                 **dict(zip(("next_at", "next_from"), (r.get("next_wipe_at"), r.get("next_wipe_from"))
                            if r.get("next_wipe_from") in wipe_next.SHOWN else (None, None)))},
        "restart": {"every_minutes": r["restart_every_min"], "first_utc": _hhmm(r["restart_at_min"]),
                    "next_at": nxt},
        "discord": r["discord"],
        "discord_community": _discord_community(r),
        "typical_players_utc": r.get("typical_players"),   # 12 values, 2-hour slots from 00:00 UTC
        "busiest_hour_utc": busy.busiest_hour_utc(r.get("typical_players")),
        "first_seen": r["first_seen"],
        "reply_ms": r["rtt_ms"],
        "peak_today": r["peak_today"],
        "players_avg_7d": None if r["players_avg_7d"] is None else round(r["players_avg_7d"], 1),
        "checked_at": r["checked_at"],
        **({"settings": r["settings"]} if r.get("settings") else {}),
    }


SORTS = {
    "players": "players DESC NULLS LAST, server_id",
    "name": "lower(name), server_id",
    "trust": "trust_score DESC NULLS LAST, players DESC NULLS LAST",
    "wipe": "coalesce(wiped_at, wipe_date::timestamptz) DESC NULLS LAST, players DESC NULLS LAST",
    "new": "first_seen DESC, server_id",
    "queue": "queue DESC NULLS LAST, players DESC NULLS LAST",
}


# ---------------------------------------------------------------- app

@asynccontextmanager
async def lifespan(app: FastAPI):
    for g in config.GAMES:
        _pool(g)
    ensure_owner_key()
    KEYS.load(force=True)
    with _pool("dayz").connection() as conn:
        owners.ensure(conn)
    stop = threading.Event()

    def flusher():
        while not stop.wait(60):
            try:
                KEYS.flush()
            except Exception:  # noqa: BLE001
                log.exception("Saving API usage failed")

    t = threading.Thread(target=flusher, daemon=True)
    t.start()
    yield
    stop.set()
    try:
        KEYS.flush()
    finally:
        for p in _pools.values():
            p.close()
        _pools.clear()


# IPinfo Lite (country and hosting per server IP) is CC BY-SA 4.0: it needs this credit, and
# anyone passing the data on must keep it (https://ipinfo.io/attribution).
IP_CREDIT = "IP address data powered by IPinfo (https://ipinfo.io), CC BY-SA 4.0"
ATTRIBUTION = {
    "ip_data": IP_CREDIT,
    "note": "Keep this credit wherever you show the country or hosting fields. LauncherDB is not "
            "affiliated with or endorsed by Valve, Steam or any game's developer.",
}

app = FastAPI(
    title="LauncherDB API",
    version="1.0",
    description=(
        "Game servers (DayZ, Rust, 7 Days to Die, SCUM) and DayZ mods, checked every 30 minutes to 2 hours, with fake, "
        "farm and duplicate listings removed and honest player counts. Send your key in the `X-API-Key` "
        "header. Answers carry an ETag: send it back in `If-None-Match` and you get 304 when nothing changed."
        "\n\n**Data credit.** "
        "[IP address data powered by IPinfo](https://ipinfo.io): the `country` field, the by-country stats "
        "and hosting details come from IPinfo Lite, licensed "
        "[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). If you show or pass on that data, "
        "keep the line \"IP address data powered by IPinfo\" with a link to ipinfo.io, and share that data "
        "under the same licence. Responses that contain it carry an `attribution` field."
        "\n\nLauncherDB is not affiliated with or endorsed by Valve, Steam or any game's developer."
    ),
    lifespan=lifespan,
)


class _Cors:
    """Any website may read the public data; only our own may use the server owners' part, with its cookie."""

    def __init__(self, app):
        self.app = app
        self.public = CORSMiddleware(app, allow_origins=["*"], allow_methods=["GET"],
                                     allow_headers=["X-API-Key", "If-None-Match"], expose_headers=["ETag"])
        self.owner = CORSMiddleware(app, allow_origins=owner_api.ORIGINS, allow_methods=["GET", "POST", "PUT", "DELETE"],
                                    allow_headers=["Content-Type"], allow_credentials=True)

    async def __call__(self, scope, receive, send):
        own = scope["type"] == "http" and scope["path"].startswith("/v1/owner/")
        await (self.owner if own else self.public)(scope, receive, send)


app.add_middleware(_Cors)
owner_api.pool = _pool
app.include_router(owner_api.router)
app.include_router(owner_pages.router)
app.include_router(owner_pages.public_router)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)


HEALTH_SECONDS = 15
_health: dict = {"at": 0.0, "body": None}


@app.get("/v1/health", tags=["general"])
def health():
    """Also read by the team hub, which posts there when a game's checks stop or a backup goes wrong. `problem`:
    source_frozen (the game's own list has stopped changing, so our checks are refused) or failing."""
    if _health["body"] and time.monotonic() - _health["at"] < HEALTH_SECONDS:
        return JSONResponse(_health["body"])
    out = {"ok": True, "version": os.environ.get("GIT_SHA", "")[:7] or None, "games": {}}
    for g in config.GAMES:
        try:
            r = _one(g, """SELECT (SELECT max(checked_at) FROM server_current) AS last_check,
                                  (SELECT error FROM scan_runs WHERE kind IN ('full', 'light') AND finished_at IS NOT NULL AND error IS DISTINCT FROM %s
                                   ORDER BY id DESC LIMIT 1) AS error""", ("interrupted (scanner restarted)",))
            out["games"][g] = {"last_check": r["last_check"],
                               "problem": None if not r["error"] else "source_frozen" if scum_master.STALE_PREFIX in r["error"] else "failing"}
        except NoData:
            out["games"][g] = {"last_check": None, "note": "no data yet"}
        except Exception:  # noqa: BLE001
            out["ok"] = False
            out["games"][g] = {"error": "database unavailable"}
    try:
        b = _one("dayz", "SELECT value FROM meta WHERE key = 'backup_status'")
        out["backup"] = json.loads(b["value"]) if b else None
    except Exception:  # noqa: BLE001
        out["backup"] = None
    body = json.loads(json.dumps(out, default=_json_default))
    if out["ok"]:
        _health.update(at=time.monotonic(), body=body)
    return JSONResponse(body, status_code=200 if out["ok"] else 503)


# ---------------------------------------------------------------- GameHub launcher feed

FEED_SECONDS = int(os.environ.get("FEED_CACHE_SECONDS", "60"))
REPORT_MAX_BYTES = 256 * 1024
REPORTS_PER_MINUTE = int(os.environ.get("REPORTS_PER_MINUTE", "20"))   # per sender (in memory only)
_reports: dict[str, deque] = defaultdict(deque)
_feed_lock = threading.Lock()


FEED_GAMES = ("dayz", "scum", "pz", "asa", "rust", "7dtd")
_feeds: dict[str, dict] = {g: {"at": 0.0, "body": b"", "etag": ""} for g in FEED_GAMES}


def _feed_body(game: str = "dayz") -> tuple[bytes, str]:
    """A launcher feed, built at most once per FEED_SECONDS (one builder at a time)."""
    f = _feeds[game]
    with _feed_lock:
        if time.monotonic() - f["at"] < FEED_SECONDS and f["body"]:
            return f["body"], f["etag"]
        now = dt.datetime.now(dt.timezone.utc)
        if game == "scum":
            servers = _rows("scum", gamehub.SCUM_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            doc = gamehub.build_scum(servers, now, ATTRIBUTION)
        elif game == "pz":
            servers = _rows("pz", gamehub.PZ_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            doc = gamehub.build_pz(servers, now, ATTRIBUTION)
        elif game == "asa":
            servers = _rows("asa", gamehub.ASA_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            doc = gamehub.build_asa(servers, now, ATTRIBUTION)
        elif game == "rust":
            servers = _rows("rust", gamehub.RUST_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            doc = gamehub.build_rust(servers, now, ATTRIBUTION)
        elif game == "7dtd":
            servers = _rows("7dtd", gamehub.SDTD_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            doc = gamehub.build_sdtd(servers, now, ATTRIBUTION)
        else:
            servers = _rows("dayz", gamehub.SERVERS_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
            ids = sorted({m for r in servers for m in (r["mod_ids"] or [])})
            mods = _rows("dayz", gamehub.MODS_SQL, {"ids": ids}) if ids else []
            doc = gamehub.build(servers, mods, now, ATTRIBUTION)
        body = json.dumps(doc, default=_json_default, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
        f.update(at=time.monotonic(), body=body, etag=etag)
        return body, etag


@app.get("/v1/servers", tags=["launcher"], summary="Servers for launchers (GameHub format): DayZ, Rust, 7 Days to Die, SCUM, Project Zomboid or ARK: Survival Ascended")
def launcher_servers(request: Request, game: str = "dayz"):
    """Every visible server in the GameHub launcher's format. No key needed; built once a
    minute and cached by Cloudflare (ETag / 304 supported).

    - `game=dayz` (default): DayZ servers with mod names and sizes.
    - `game=scum`: SCUM servers from SCUM's own master list (address, players, version, country,
      official, password, playstyle from the name, in-game time, trust, wipe date, Discord).
    - `game=pz`: Project Zomboid public dedicated servers (hidden and player-hosted left out):
      address, query port, map, build, PvP, modded, whitelist, mod count, trust, wipe date, Discord.
      Mod names and the description aren't included: read them from the server (A2S_RULES).
    - `game=asa`: ARK: Survival Ascended official servers and Nitrado-hosted community servers
      (empty password-protected rentals left out): map, build, official, PvE, password, BattlEye,
      platforms, cluster, in-game day, CurseForge mod IDs. ARK servers can't be queried by
      address, so this is all a launcher gets; other hosts' servers aren't covered.
    - `game=rust`: address, queue, official, password, plus `rust`: last wipe, wipe cycle, team
      limit, gather rate (from the name), modes and region. `tags` has `secure` where every player needs TPM and
      Secure Boot.
    - `game=7dtd`: address, world, difficulty, PvP mode, language, EAC, crossplay, modded
      (null when the server never sent its settings).

    Fields: see launcherdb/gamehub.py."""
    game = (game or "dayz").strip().lower()
    if game not in FEED_GAMES:
        raise HTTPException(404, f"No launcher feed for {game!r}; available: {', '.join(FEED_GAMES)}")
    body, etag = _feed_body(game)
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={FEED_SECONDS}, s-maxage={FEED_SECONDS}"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


HISTORY_SECONDS = int(os.environ.get("HISTORY_CACHE_SECONDS", "600"))
HISTORY_PER_MINUTE = int(os.environ.get("HISTORY_PER_MINUTE", "60"))   # per visitor (in memory only)
HISTORY_DAYS = (1, 7, 14)
HISTORY_DAILY = 30
_history: dict[tuple[str, int, int], tuple[float, bytes, str]] = {}
_history_hits: dict[str, deque] = defaultdict(deque)
_history_lock = threading.Lock()

# The same count as the feed: the server's own figure when its player list confirms it, else
# the lower of its own and Steam's. Everything comes from player_checks (kept 90 days), not
# server_snapshots, so verdicts corrected later (playerlist.rejudge) show in the daily rows too.
_HISTORY_COUNT = """coalesce(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
    ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END, 0)"""


def _uptime_doc(g: str, server_id: int, now: dt.datetime) -> dict | None:
    """None for servers that aren't tracked: ones that never answer us, ARK rentals with a password."""
    if not _one(g, "SELECT 1 AS ok WHERE to_regclass('server_outages') IS NOT NULL"):
        return None   # first start after an update: the scanner creates the tables
    row = _one(g, "SELECT since FROM server_uptime WHERE server_id = %s", (server_id,))
    if not row:
        return None
    outages = _rows(g, "SELECT started_at, ended_at FROM server_outages WHERE server_id = %s", (server_id,))
    return uptime.summary(row["since"], [(o["started_at"], o["ended_at"]) for o in outages], now,
                          "list" if g in ("scum", "asa") else "answers")


def _history_doc(g: str, server_id: int, days: int, now: dt.datetime) -> dict:
    seen = _one(g, """SELECT 1 AS ok FROM server_current
                      WHERE server_id = %s AND (trust_score IS NULL OR trust_score >= %s)""",
                (server_id, gamehub.FEED_MIN_TRUST))
    if not seen:
        raise HTTPException(404, "No such server in the launcher feed")
    points = _rows(g, f"""
        SELECT (extract(epoch FROM checked_at) * 1000)::bigint AS t, {_HISTORY_COUNT} AS players,
               max_players, online OR coalesce(steam_players, 0) > 0 AS online,   -- Steam saw players: it was up
               false AS quick
        FROM player_checks WHERE server_id = %s AND checked_at > %s
        UNION ALL
        SELECT (extract(epoch FROM checked_at) * 1000)::bigint, players, max_players, true, true
        FROM quick_checks WHERE server_id = %s AND checked_at > %s ORDER BY t""",
        (server_id, now - dt.timedelta(days=days)) * 2)
    # the daily average uses regular checks only (evenly spaced); peaks use both
    daily = _rows(g, f"""
        SELECT (checked_at AT TIME ZONE 'UTC')::date AS date, round(avg({_HISTORY_COUNT}))::int AS avg,
               max({_HISTORY_COUNT}) AS peak
        FROM player_checks WHERE server_id = %s AND checked_at >= %s GROUP BY 1 ORDER BY 1""",
        (server_id, dt.datetime.combine(now.date() - dt.timedelta(days=HISTORY_DAILY - 1), dt.time(),
                                        dt.timezone.utc)))
    quick = {r["date"]: r["peak"] for r in _rows(g, """
        SELECT (checked_at AT TIME ZONE 'UTC')::date AS date, max(players) AS peak
        FROM quick_checks WHERE server_id = %s GROUP BY 1""", (server_id,))}
    for r in daily:
        r["peak"] = max(r["peak"], quick.get(r["date"], 0))
    day_ago = int((now - dt.timedelta(hours=24)).timestamp() * 1000)   # days is 1 or more
    last_day = [r["players"] for r in points if r["t"] > day_ago]
    if days > 1:   # charts of a week or more: a point per half hour, a regular check's if there is one
        slots = {}
        for r in points:
            k = r["t"] // 1_800_000
            if k not in slots or not r["quick"] or slots[k]["quick"]:
                slots[k] = r
        points = list(slots.values())
    return {
        "id": server_id, "game": g,
        # online: false only where the server didn't answer that check
        "points": [{"t": r["t"], "players": r["players"], "maxPlayers": r["max_players"],
                    **({} if r["online"] else {"online": False})} for r in points],
        "daily": daily, "peak24h": max(last_day) if last_day else None,
        "uptime": _uptime_doc(g, server_id, now),
    }


@app.get("/v1/servers/{server_id}/history", tags=["launcher"], summary="Player history of one server, for launcher charts")
def launcher_server_history(request: Request, server_id: int, game: str = "dayz", days: int = 7):
    """Players over time for one server in the launcher feed. No key needed; cached 10 minutes
    (ETag / 304 supported).

    - `server_id`: the `id` from `/v1/servers`. Ids are only unique within a game, so pass the
      same `game` as for the feed (dayz, rust, 7dtd, scum, pz, asa).
    - `days`: 1, 7 or 14: how far `points` go back (1: every check, about every 10 minutes
      on busy DayZ, Rust and 7 Days to Die servers; 7 and 14: one per half hour). `daily` always covers up to
      30 days (UTC), as far as our own checks go.

    `uptime` (null if we can't tell): `percent1d`, `percent7d`, `percent30d` (null for the first 20
    hours), `daysCovered` (up to 30: how much of the 30 days we have), `outages30d`, `lastOutage`
    (`from`, `to` or null while down, `minutes`) and `basis`: `answers` = it answered our checks,
    `list` = it was on the game's own server list (SCUM, ARK). Down means two missed checks in a row.

    Counts are the feed's: inflated ones are already corrected. A point has `online: false` when
    the server didn't answer that check."""
    game = (game or "dayz").strip().lower()
    if game not in FEED_GAMES:
        raise HTTPException(404, f"No launcher feed for {game!r}; available: {', '.join(FEED_GAMES)}")
    if days not in HISTORY_DAYS:
        raise HTTPException(400, f"days must be one of: {', '.join(map(str, HISTORY_DAYS))}")
    if not 0 < server_id < 2 ** 63:
        raise HTTPException(404, "No such server in the launcher feed")
    sender = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    mono = time.monotonic()
    ck = (game, server_id, days)
    with _history_lock:
        q = _history_hits[sender]
        while q and mono - q[0] > 60:
            q.popleft()
        if len(q) >= HISTORY_PER_MINUTE:
            raise HTTPException(429, f"Rate limit: {HISTORY_PER_MINUTE} requests a minute", {"Retry-After": "60"})
        q.append(mono)
        if len(_history_hits) > 50000:
            _history_hits.clear()
        hit = _history.get(ck)
    if hit is None or mono - hit[0] >= HISTORY_SECONDS:
        now = dt.datetime.now(dt.timezone.utc)
        doc = _history_doc(game, server_id, days, now)
        # the ETag covers the data, not generatedAt, so an unchanged history stays a 304
        etag = '"' + hashlib.sha1(json.dumps(doc, default=_json_default).encode()).hexdigest()[:20] + '"'
        doc["generatedAt"] = int(now.timestamp() * 1000)
        hit = (mono, json.dumps(doc, default=_json_default, separators=(",", ":")).encode(), etag)
        with _history_lock:
            if len(_history) > 5000:
                _history.clear()
            _history[ck] = hit
    headers = {"ETag": hit[2], "Cache-Control": f"public, max-age={HISTORY_SECONDS}, s-maxage={HISTORY_SECONDS}"}
    if _etag_matches(request, hit[2]):
        return Response(status_code=304, headers=headers)
    return Response(hit[1], media_type="application/json", headers=headers)


@app.get("/v1/servers/{server_id}/page", tags=["launcher"], summary="What the owner wrote about their server")
def owner_page(request: Request, server_id: int, game: str = "dayz"):
    """Written by the server's proved owner, not measured or checked by us: show it as theirs, apart from our own
    figures. No key needed; cached a minute. `page` is null when there is nothing to show.

    Every field can be missing: `description` (line breaks count), `rules`, `links` (by kind), `wipe` (`cycle`,
    `next` in UTC, `note`), `restarts` (`times` in `timezone`), `styles`, `languages`,
    `banner` (address of a 1200 x 300 picture), and `updatedAt`.

    All of it is plain text: escape it, never insert it as HTML, and give links rel="nofollow ugc noopener"."""
    game = (game or "dayz").strip().lower()
    if game not in FEED_GAMES:
        raise HTTPException(404, f"No launcher feed for {game!r}; available: {', '.join(FEED_GAMES)}")
    if not 0 < server_id < 2 ** 63 or not _one(game, """SELECT 1 AS ok FROM server_current
            WHERE server_id = %s AND (trust_score IS NULL OR trust_score >= %s)""", (server_id, gamehub.FEED_MIN_TRUST)):
        raise HTTPException(404, "No such server in the launcher feed")
    page = owner_pages.public(game, server_id, dt.datetime.now(dt.timezone.utc))
    return _public_json(request, json.dumps({"id": server_id, "game": game, "writtenBy": "owner", "page": page},
                                            default=_json_default, separators=(",", ":")).encode(), 60)


@app.post("/v1/servers/mods", tags=["launcher"], status_code=202,
          summary="Mod lists reported by launchers (stored for review)")
async def launcher_mod_report(request: Request):
    """GameHub posts the mod lists it reads from servers here. The format isn't settled yet, so
    reports are kept as sent (no IP address or other client details) for review, and not used."""
    sender = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    now_m = time.monotonic()
    with _feed_lock:
        q = _reports[sender]
        while q and now_m - q[0] > 60:
            q.popleft()
        if len(q) >= REPORTS_PER_MINUTE:
            raise HTTPException(429, "Too many reports")
        q.append(now_m)
        if len(_reports) > 50000:
            _reports.clear()
    raw = await request.body()
    if len(raw) > REPORT_MAX_BYTES:
        raise HTTPException(413, "Report too large")
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        raise HTTPException(400, "Body must be JSON")
    with _pool("dayz").connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO public.launcher_reports (body, bytes) VALUES (%s, %s)",
                    (psycopg.types.json.Jsonb(body), len(raw)))
    return {"accepted": True}


# ---------------------------------------------------------------- public stats (websites)

STATS_SQL = """
SELECT count(*) AS servers, count(*) FILTER (WHERE players > 0) AS servers_with_players,
       coalesce(sum(players), 0) AS players
FROM server_current WHERE trust_score IS NULL OR trust_score >= %(min_trust)s
"""
PEAK_SQL = """
SELECT coalesce(max(p), 0) AS peak FROM (
    SELECT checked_at, sum(players) AS p FROM check_totals
    WHERE dim = 'all' AND checked_at > now() - interval '24 hours' GROUP BY checked_at) x
"""
MODS_IN_USE_SQL = """
SELECT count(DISTINCT m) AS n FROM server_current, unnest(mod_ids) AS m
WHERE players > 0 AND (trust_score IS NULL OR trust_score >= %(min_trust)s)
"""
_stats: dict[str, Any] = {"at": 0.0, "body": b"", "etag": ""}
_stats_lock = threading.Lock()


def _game_stats(game: str) -> dict | None:
    try:
        row = _one(game, STATS_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
        peak = _one(game, PEAK_SQL)
        out = {"servers": row["servers"], "serversWithPlayers": row["servers_with_players"],
               "players": row["players"], "peakPlayers24h": max(peak["peak"], row["players"])}
        if game == "dayz":
            out["modsInUse"] = _one(game, MODS_IN_USE_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})["n"]
        return out
    except Exception:   # a game without data yet (or a hiccup) leaves the others standing
        log.exception("Public stats for %s failed", game)
        return None


@app.get("/v1/stats", tags=["general"], summary="Headline numbers per game (public, for websites)")
def public_stats(request: Request):
    """No key needed. Per game: servers in the list (the same ones as the launcher feed), servers
    with players, players now (honest counts), the 24-hour peak, and for DayZ the number of
    different mods on servers with players. Updated once a minute; a few hundred bytes."""
    with _stats_lock:
        if time.monotonic() - _stats["at"] >= FEED_SECONDS or not _stats["body"]:
            doc = {"generatedAt": int(time.time() * 1000),
                   "games": {g: v for g in config.GAMES if (v := _game_stats(g)) is not None},
                   "source": "LauncherDB"}
            body = json.dumps(doc, separators=(",", ":")).encode()
            _stats.update(at=time.monotonic(), body=body,
                          etag='"' + hashlib.sha1(body).hexdigest()[:20] + '"')
        body, etag = _stats["body"], _stats["etag"]
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={FEED_SECONDS}, s-maxage={FEED_SECONDS}"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/v1/stats/updates", tags=["general"], summary="Game updates: how fast servers follow, and what happens to players and mods (public, for websites)")
def public_updates(request: Request):
    """No key needed. For every game the updates since our records began, newest first: when each showed up,
    the share of servers on it after 0, 1, 2, 3 and 7 days (`new`; `older`: still behind; `silent`: not answering,
    `silent_usual`: the same a week earlier), hours until 50, 80 and 90% had it, and average players on days 1 to 3
    against a week before. DayZ also: which mods got a Workshop update after it. `progress` follows the newest update
    check by check. What happened after an update isn't proof that the update caused it (updates.py)."""
    def game(g: str) -> dict | None:
        try:
            got = {r["key"]: json.loads(r["value"]) for r in
                   _rows(g, "SELECT key, value FROM meta WHERE key IN ('updates_report', 'updates_live')")}
        except Exception:   # noqa: BLE001 - a game without data yet leaves the others standing
            return None
        live = got.get("updates_live") or {}
        return updates.public(got.get("updates_report"), live.get("now"), live.get("progress"))
    body = json.dumps({"games": {g: v for g in config.GAMES if (v := game(g)) is not None}, "source": "LauncherDB"},
                      separators=(",", ":"), ensure_ascii=False).encode()
    return _public_json(request, body)


def _public_json(request: Request, body: bytes, seconds: int = 600) -> Response:
    etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={seconds}, s-maxage={seconds}"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/v1/stats/new-maps", tags=["general"], summary="New DayZ maps and how they do after their launch (public, for websites)")
def public_new_maps(request: Request):
    """No key needed. Each new map that launched in the last 90 days: servers, average and peak players and how full
    they are for every day since, the servers it came from, mods they run, and which other maps gained or lost
    share. Worked out once a day up to yesterday (new_maps.py explains the figures)."""
    rep = _one("dayz", "SELECT value FROM meta WHERE key = 'new_maps'")
    body = json.dumps({**new_maps.public(json.loads(rep["value"]) if rep else {}), "source": "LauncherDB"},
                      separators=(",", ":"), ensure_ascii=False).encode()
    return _public_json(request, body)


@app.get("/v1/games", tags=["general"])
def games(request: Request, key: Key = Depends(require_key)):
    def build():
        out = []
        for g, info in config.GAMES.items():
            try:
                r = _one(g, """SELECT max(checked_at) AS last_check, count(*) AS servers,
                                      count(*) FILTER (WHERE players > 0) AS servers_with_players,
                                      coalesce(sum(players), 0) AS players
                               FROM server_current""") or {}
            except NoData:
                r = {"last_check": None, "servers": 0, "servers_with_players": 0, "players": 0}
            out.append({"game": g, "name": info["name"], **r})
        return {"games": out, "attribution": ATTRIBUTION}
    return answer(request, build)


@app.get("/v1/{game}/servers", tags=["servers"])
def servers(
    request: Request,
    game: str,
    key: Key = Depends(require_key),
    search: str | None = Query(None, description="Part of the server name"),
    map: str | None = Query(None, description="Map, as shown (e.g. Chernarus, Procedural Map)"),
    country: str | None = Query(None, description="Two-letter country code"),
    official: bool | None = None,
    modded: bool | None = None,
    perspective: str | None = Query(None, description="1PP or 3PP (DayZ)"),
    tag: str | None = Query(None, description="Has this tag (e.g. weekly, pve, battleye)"),
    online: bool | None = None,
    min_players: int | None = Query(None, ge=0),
    min_trust: int | None = Query(None, ge=0, le=100, description=f"Default {FREE_MIN_TRUST}"),
    sort: str = Query("players", description=", ".join(SORTS)),
    limit: int = Query(100, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    g = _game(game)
    if sort not in SORTS:
        raise HTTPException(400, f"sort must be one of: {', '.join(SORTS)}")
    where, p = ["trust_score >= %(min_trust)s"], {"min_trust": FREE_MIN_TRUST if min_trust is None else min_trust}
    if search:
        where.append("name ILIKE %(search)s")
        p["search"] = f"%{search}%"
    if map:
        where.append("lower(map) = lower(%(map)s)")
        p["map"] = map
    if country:
        where.append("country = upper(%(country)s)")
        p["country"] = country
    for name, val in (("official", official), ("modded", modded), ("online", online)):
        if val is not None:
            where.append(f"{name} = %({name})s")
            p[name] = val
    if perspective:
        where.append("perspective = upper(%(perspective)s)")
        p["perspective"] = perspective
    if tag:
        where.append("%(tag)s = ANY(tags)")
        p["tag"] = tag
    if min_players is not None:
        where.append("players >= %(min_players)s")
        p["min_players"] = min_players
    sql_where = " AND ".join(where)

    def build():
        now = dt.datetime.now(dt.timezone.utc)
        total = _one(g, f"SELECT count(*) AS n, max(checked_at) AS t FROM server_current WHERE {sql_where}", p)
        rows = _rows(g, f"SELECT * FROM server_current WHERE {sql_where} ORDER BY {SORTS[sort]} "
                        f"LIMIT %(limit)s OFFSET %(offset)s", {**p, "limit": limit, "offset": offset})
        return {"game": g, "checked_at": total["t"], "total": total["n"], "limit": limit, "offset": offset,
                "servers": [server_out(r, now) for r in rows], "attribution": ATTRIBUTION}
    return answer(request, build)


def _discord_community(r: dict) -> dict | None:
    """Name and size of the server's Discord, once its invite was looked up (discord_invites.py)."""
    if r.get("discord_status") != "ok":
        return None
    return {"code": r.get("discord_code"), "name": r.get("discord_name"), "members": r.get("discord_members"),
            "online": r.get("discord_online")}


def _server_or_404(g: str, sid: int, key: Key) -> dict:
    r = _one(g, """SELECT c.*, d.code AS discord_code, d.guild_name AS discord_name, d.members AS discord_members,
                          d.online AS discord_online, d.status AS discord_status
                   FROM server_current c LEFT JOIN discord_invites d ON d.link = c.discord
                   WHERE c.server_id = %s""", (sid,))
    if r is None and key.tier == "owner":     # the owner can look at hidden servers too
        r = _one(g, """SELECT s.id AS server_id, NULL::timestamptz AS checked_at, s.current_name AS name, s.ip,
                              s.game_port, s.query_port, coalesce(s.map_name, s.map) AS map, s.version,
                              false AS online, NULL::int AS players, NULL::int AS max_players, NULL::int AS queue,
                              s.is_official AS official, NULL::bool AS modded, NULL::text AS perspective,
                              NULL::bool AS password, NULL::text AS country, s.tags, s.trust_score,
                              s.wipe_date, s.wiped_at, s.restart_every_min, s.restart_at_min, s.discord,
                              s.first_seen, NULL::smallint AS rtt_ms, NULL::int AS mods,
                              NULL::int AS peak_today, NULL::real AS players_avg_7d, s.settings
                       FROM servers s WHERE s.id = %s""", (sid,))
    if r is None:
        raise HTTPException(404, "No such visible server")
    return r


@app.get("/v1/{game}/servers/{server_id}", tags=["servers"])
def server(request: Request, game: str, server_id: int, key: Key = Depends(require_key)):
    g = _game(game)

    def build():
        now = dt.datetime.now(dt.timezone.utc)
        out = server_out(_server_or_404(g, server_id, key), now)
        if config.GAMES[g]["schema"] == "public":    # DayZ: the mod list, in load order
            out["mod_list"] = _rows(g, """
                SELECT m.workshop_id AS id, coalesce(m.title, m.name_on_servers) AS title, sm.load_order,
                       m.file_size, m.updated_at, m.status,
                       sm.mod_id = ANY(coalesce(s.mods_outdated, '{}')) AS outdated
                FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists
                                     WHERE server_id = %s AND mod_ids <> '{}')) sm
                JOIN mods m ON m.workshop_id = sm.mod_id JOIN servers s ON s.id = sm.server_id
                WHERE sm.server_id = %s
                ORDER BY sm.load_order""", (server_id, server_id))
            # outdated: the server runs an older version than the Workshop's (players may not be able to join)
        if g == "rust":    # as the server describes itself: plain text and http(s) links, still unchecked
            out["details"] = _one(g, """SELECT description, website, header_image, logo_image, map_url, world_size,
                                             world_seed, mode_name, pve, changed_at
                                      FROM rust_details WHERE server_id = %s""", (server_id,))
        out["names"] = _rows(g, """SELECT name, first_seen, last_seen FROM server_names WHERE server_id = %s
                                   ORDER BY last_seen DESC LIMIT 10""", (server_id,))
        if key.tier == "owner":
            out["owner"] = _owner_details(g, server_id)
            if g == "rust":
                out["owner"]["performance"] = _rows(g, """
                    SELECT date, checks, fps_min, fps_max, round(fps_sum::numeric / checks, 1)::float AS fps_average,
                           entities_max, memory_max_mb, uptime_s, last_at,
                           list_checks, list_players, list_over, list_over_checks
                    FROM rust_performance WHERE server_id = %s ORDER BY date DESC LIMIT 30""", (server_id,))
        out["attribution"] = ATTRIBUTION
        return out
    return answer(request, build)


def _owner_details(g: str, sid: int) -> dict:
    s = _one(g, """SELECT s.trust_reasons, s.excluded, s.override, s.main_server_id, s.fingerprint,
                          s.bm_id, s.bm_rank, s.bm_first_seen, s.steam_id,
                          i.asn, i.as_name, i.as_domain, i.provider, i.provider_kind, i.ptr, i.block_handle
                   FROM servers s LEFT JOIN ip_info i ON i.ip = s.ip WHERE s.id = %s""", (sid,))
    links = _rows(g, """SELECT server_id, main_server_id, method, confidence FROM server_links
                        WHERE server_id = %s OR main_server_id = %s""", (sid, sid))
    recent = _rows(g, """SELECT checked_at, online, steam_players, a2s_players, list_count, list_verdict, queue, rtt_ms
                         FROM player_checks WHERE server_id = %s ORDER BY checked_at DESC LIMIT 12""", (sid,))
    rs = _rows(g, """SELECT restarted_at, kind FROM server_restarts WHERE server_id = %s
                     ORDER BY restarted_at DESC LIMIT 20""", (sid,))
    wiped = _rows(g, """SELECT * FROM wipe_results WHERE server_id = %s ORDER BY wiped_at DESC LIMIT 20""", (sid,))
    return {**(s or {}), "duplicate_links": links, "recent_checks": recent, "recent_restarts": rs, "wipe_results": wiped}


@app.get("/v1/{game}/servers/{server_id}/history", tags=["servers"])
def server_history(request: Request, game: str, server_id: int, key: Key = Depends(require_key),
                   days: int = Query(30, ge=1, le=365),
                   resolution: str = Query("day", description="day, or check (every check, up to 14 days)")):
    g = _game(game)
    _server_or_404(g, server_id, key)

    def build():
        if resolution == "check":
            rows = _rows(g, """
                SELECT checked_at AS at, online,
                       CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                            ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END
                           AS players,
                       max_players, queue
                FROM player_checks WHERE server_id = %s AND checked_at > now() - make_interval(days => %s)
                ORDER BY checked_at""", (server_id, min(days, 14)))
        elif resolution == "day":
            rows = _rows(g, """
                SELECT date, players_peak AS peak, round(players_sum::numeric / nullif(checks, 0), 1) AS average,
                       max_players, queue_peak, round(answered_checks::numeric / nullif(checks, 0), 2) AS uptime,
                       name, map_name AS map, version
                FROM server_snapshots WHERE server_id = %s AND date > current_date - %s ORDER BY date""",
                (server_id, days))
        else:
            raise HTTPException(400, "resolution must be day or check")
        return {"game": g, "server_id": server_id, "resolution": resolution, "points": rows}
    return answer(request, build)


@app.get("/v1/{game}/stats", tags=["stats"])
def stats(request: Request, game: str, key: Key = Depends(require_key)):
    g = _game(game)

    def build():
        last = _one(g, "SELECT max(checked_at) AS t FROM check_totals")
        t = last["t"] if last else None
        kinds = _rows(g, """SELECT kind, servers, answered, with_players, players, queued FROM check_totals
                            WHERE checked_at = %s AND dim = 'all' ORDER BY players DESC""", (t,))
        maps = _rows(g, """SELECT value AS map, sum(servers) AS servers, sum(with_players) AS with_players,
                                  sum(players) AS players
                           FROM check_totals WHERE checked_at = %s AND dim = 'map'
                           GROUP BY value ORDER BY 4 DESC LIMIT 25""", (t,))
        countries = _rows(g, """SELECT value AS country, sum(servers) AS servers, sum(players) AS players
                                FROM check_totals WHERE checked_at = %s AND dim = 'country'
                                GROUP BY value ORDER BY 3 DESC LIMIT 25""", (t,))
        steam = _one(g, """SELECT steam_total_players FROM scan_runs WHERE steam_total_players IS NOT NULL
                           ORDER BY id DESC LIMIT 1""")
        peak = _one(g, """SELECT checked_at, sum(players) AS players FROM check_totals
                          WHERE dim = 'all' AND checked_at > now() - interval '24 hours'
                          GROUP BY 1 ORDER BY 2 DESC LIMIT 1""")
        return {
            "game": g, "checked_at": t,
            "players": sum(k["players"] for k in kinds), "servers": sum(k["servers"] for k in kinds),
            "servers_with_players": sum(k["with_players"] for k in kinds),
            "steam_total_players": steam["steam_total_players"] if steam else None,
            "peak_24h": peak, "by_kind": kinds, "by_map": maps, "by_country": countries,
            "attribution": ATTRIBUTION,
        }
    return answer(request, build)


@app.get("/v1/{game}/stats/history", tags=["stats"])
def stats_history(request: Request, game: str, key: Key = Depends(require_key),
                  days: int = Query(7, ge=1, le=3650)):
    g = _game(game)

    def build():
        rows = _rows(g, """
            SELECT checked_at AS at, sum(players) AS players, sum(players) FILTER (WHERE kind = 'official') AS official,
                   sum(servers) AS servers, sum(with_players) AS servers_with_players, sum(queued) AS queued
            FROM check_totals WHERE dim = 'all' AND checked_at > now() - make_interval(days => %s)
            GROUP BY 1 ORDER BY 1""", (days,))
        return {"game": g, "days": days, "points": rows}
    return answer(request, build)


MOD_GAMES = ("dayz", "asa", "pz")   # games whose servers report mod lists (see mod_usage.py)


def _dayz_only(game: str) -> str:
    g = _game(game)
    if config.GAMES[g]["schema"] != "public":
        raise HTTPException(404, "Mods are tracked for DayZ only")
    return g


def _mod_game(game: str) -> str:
    g = _game(game)
    if g not in MOD_GAMES:
        raise HTTPException(404, "Mods are tracked for DayZ, ARK: Survival Ascended and Project Zomboid only")
    return g


def _mod_links(g: str, mod_id: int) -> dict:
    """DayZ: Steam Workshop. ARK: the id is a CurseForge project ID (names not looked up yet).
    Zomboid: servers report internal names only; the id is our own key for the name."""
    if g == "dayz":
        return {"workshop_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={mod_id}"}
    if g == "asa":
        return {"curseforge_id": mod_id}
    return {"internal_name_key": True}


MOD_SORTS = {"servers": "servers DESC, players DESC", "players": "players DESC, servers DESC",
             "subscribers": "subscribers DESC NULLS LAST", "updated": "updated_at DESC NULLS LAST"}


@app.get("/v1/{game}/mods", tags=["mods"])
def mods(request: Request, game: str, key: Key = Depends(require_key),
         search: str | None = None, sort: str = Query("servers", description=", ".join(MOD_SORTS)),
         limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0)):
    g = _mod_game(game)
    if sort not in MOD_SORTS:
        raise HTTPException(400, f"sort must be one of: {', '.join(MOD_SORTS)}")

    def build():
        p = {"search": f"%{search}%" if search else None, "limit": limit, "offset": offset}
        rows = _rows(g, f"""
            WITH used AS (
                SELECT sm.mod_id, count(*) AS servers, coalesce(sum(c.players), 0) AS players
                FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists WHERE mod_ids <> '{{}}')) sm
                JOIN server_current c ON c.server_id = sm.server_id GROUP BY sm.mod_id
            )
            SELECT m.workshop_id AS id, coalesce(m.title, m.name_on_servers) AS title, m.subscribers,
                   m.updated_at, m.file_size, m.status, u.servers, u.players,
                   count(*) OVER () AS total
            FROM used u JOIN mods m ON m.workshop_id = u.mod_id
            WHERE %(search)s::text IS NULL OR coalesce(m.title, m.name_on_servers) ILIKE %(search)s
            ORDER BY {MOD_SORTS[sort]} LIMIT %(limit)s OFFSET %(offset)s""", p)
        total = rows[0]["total"] if rows else 0
        for r in rows:
            r.pop("total", None)
            r.update(_mod_links(g, r["id"]))
        return {"game": g, "total": total, "limit": limit, "offset": offset, "mods": rows}
    return answer(request, build)


@app.get("/v1/{game}/mods/{mod_id}", tags=["mods"])
def mod(request: Request, game: str, mod_id: int, key: Key = Depends(require_key)):
    g = _mod_game(game)

    def build():
        m = _one(g, """SELECT workshop_id AS id, coalesce(title, name_on_servers) AS title, author_steam_id,
                              tags, file_size, created_at, updated_at, subscribers, lifetime_subscribers,
                              favourites, views, status
                       FROM mods WHERE workshop_id = %s""", (mod_id,))
        if m is None:
            raise HTTPException(404, "No such mod")
        m.update(_mod_links(g, mod_id))
        m["servers"] = _rows(g, """
            SELECT c.server_id AS id, c.name, c.map, c.players, c.max_players, c.country
            FROM server_mods_on((SELECT max(to_date) FROM server_mod_lists WHERE mod_ids <> '{}')) sm
            JOIN server_current c ON c.server_id = sm.server_id
            WHERE sm.mod_id = %s
            ORDER BY c.players DESC NULLS LAST LIMIT 100""", (mod_id,))
        m["updates"] = [r["updated_at"] for r in _rows(
            g, "SELECT updated_at FROM mod_updates WHERE mod_id = %s ORDER BY updated_at DESC LIMIT 200", (mod_id,))]
        m["subscribers_by_day"] = _rows(
            g, "SELECT date, subscribers FROM mod_daily WHERE mod_id = %s ORDER BY date DESC LIMIT 365", (mod_id,))
        m["attribution"] = ATTRIBUTION
        return m
    return answer(request, build)


# ---------------------------------------------------------------- owner only

class NewKey(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    contact: str | None = Field(None, max_length=200)
    tier: str = Field("free", pattern="^(free|owner)$")
    per_minute: int = Field(60, ge=1, le=100000)
    per_day: int = Field(10000, ge=1, le=100000000)


@app.post("/v1/admin/keys", tags=["owner"])
def create_key(body: NewKey, key: Key = Depends(require_owner)):
    raw = new_key()
    r = _one("dayz", """INSERT INTO public.api_keys (key_hash, key_prefix, name, contact, tier, per_minute, per_day)
                        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at""",
             (hash_key(raw), raw[:8], body.name, body.contact, body.tier, body.per_minute, body.per_day))
    KEYS.load(force=True)
    return {"id": r["id"], "key": raw, "name": body.name, "tier": body.tier, "per_minute": body.per_minute,
            "per_day": body.per_day, "created_at": r["created_at"].isoformat(),
            "note": "This is the only time the key is shown. Only its hash is stored."}


@app.get("/v1/admin/keys", tags=["owner"])
def list_keys(key: Key = Depends(require_owner)):
    rows = _rows("dayz", """
        SELECT k.id, k.key_prefix, k.name, k.contact, k.tier, k.per_minute, k.per_day, k.created_at,
               k.revoked_at, k.last_used_at,
               (SELECT coalesce(sum(requests), 0) FROM public.api_usage u
                WHERE u.key_id = k.id AND u.date = current_date) AS requests_today
        FROM public.api_keys k ORDER BY k.id""")
    return JSONResponse(json.loads(json.dumps({"keys": rows}, default=_json_default)))


@app.delete("/v1/admin/keys/{key_id}", tags=["owner"])
def revoke_key(key_id: int, key: Key = Depends(require_owner)):
    if key_id == key.id:
        raise HTTPException(400, "That is the key you are using")
    r = _one("dayz", "UPDATE public.api_keys SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL "
                     "RETURNING id", (key_id,))
    if r is None:
        raise HTTPException(404, "No such active key")
    KEYS.load(force=True)
    return {"revoked": key_id}


@app.get("/v1/admin/usage", tags=["owner"])
def usage(key: Key = Depends(require_owner), days: int = Query(7, ge=1, le=365)):
    rows = _rows("dayz", """
        SELECT u.date, k.id AS key_id, k.name, u.endpoint, u.requests
        FROM public.api_usage u JOIN public.api_keys k ON k.id = u.key_id
        WHERE u.date > current_date - %s ORDER BY u.date DESC, u.requests DESC""", (days,))
    return JSONResponse(json.loads(json.dumps({"usage": rows}, default=_json_default)))


@app.get("/v1/{game}/admin/networks", tags=["owner"])
def fake_networks(request: Request, game: str, key: Key = Depends(require_owner)):
    g = _game(game)
    return answer(request, lambda: {"game": g, "networks": _rows(
        g, "SELECT * FROM fake_networks ORDER BY servers DESC NULLS LAST LIMIT 200")})


@app.get("/v1/{game}/admin/suspect-counts", tags=["owner"])
def suspect_counts_report(request: Request, game: str, key: Key = Depends(require_owner)):
    """Servers whose own player count looks inflated (own count far above Steam's, or a login
    queue always equal to the player count) over the last 3 days. Measured only: nothing is
    hidden or recounted."""
    g = _game(game)

    def build():
        with _pool(g).connection() as conn, conn.cursor() as cur:
            return {"game": g, **suspect_counts.report(cur)}
    return answer(request, build)


@app.get("/v1/dayz/admin/mod-report", tags=["owner"])
def mod_report_latest(request: Request, key: Key = Depends(require_owner)):
    """The daily mod report (mod_report.py): Workshop keep rates and upkeep, abandoned, removed and
    out-of-date mods, and which mods go with busy servers (each network counted once)."""
    def build():
        with _pool("dayz").connection() as conn:
            return mod_report.latest(conn) or {"report": None, "note": "first report runs after the next DayZ check"}
    return answer(request, build)


@app.get("/v1/dayz/admin/new-maps", tags=["owner"])
def new_maps_all(request: Request, key: Key = Depends(require_owner)):
    """New maps (new_maps.py) with everything: also maps not launched yet, old maps that came back, and what
    happened to the other servers of the communities that run a new map."""
    def build():
        rep = _one("dayz", "SELECT value FROM meta WHERE key = 'new_maps'")
        return {"game": "dayz", "report": json.loads(rep["value"]) if rep else None}
    return answer(request, build)


@app.get("/v1/{game}/admin/mod-usage", tags=["owner"])
def mod_usage_latest(request: Request, game: str, key: Key = Depends(require_owner)):
    """Daily mod usage for ARK and Project Zomboid (mod_usage.py): most-used mods, mods on busy
    servers, 7-day adds, drops and movers, from our own mod history."""
    g = _game(game)
    if g not in ("asa", "pz"):
        raise HTTPException(404, "Mod usage is for asa and pz; DayZ has /v1/dayz/admin/mod-report")

    def build():
        with _pool(g).connection() as conn:
            return mod_usage.latest(conn) or {"report": None, "note": "first report runs after the next check"}
    return answer(request, build)


@app.get("/v1/{game}/admin/hosts", tags=["owner"])
def host_turnover(request: Request, game: str, days: int = Query(30, ge=1, le=365), key: Key = Depends(require_owner)):
    """Server turnover per hosting company (hosts.py): the latest weekly summary and daily counts of
    new, gone, resold, renamed and moved servers. Estimates from what we see, not the hosts' figures."""
    g = _game(game)

    def build():
        rep = _one(g, "SELECT value FROM meta WHERE key = 'hosts_report'")
        return {"game": g, "summary": json.loads(rep["value"]) if rep else None, "attribution": ATTRIBUTION,
                "daily": _rows(g, "SELECT * FROM host_daily WHERE date > current_date - %s::int ORDER BY date DESC, servers DESC",
                               (days,))}
    return answer(request, build)


def _month(month: str | None) -> str:
    month = month or (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).strftime("%Y-%m")
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        raise HTTPException(400, "month must look like 2026-12")
    return month


@app.get("/v1/admin/hosting-report", tags=["owner"], response_class=PlainTextResponse)
def hosting_report(month: str | None = None, key: Key = Depends(require_owner)):
    """The month's hosting market report for all games, as Markdown (hosts_month.py). Default: the running month."""
    month, reports = _month(month), {}
    for g in config.GAMES:
        try:
            r = _one(g, "SELECT value FROM meta WHERE key = %s", (f"hosts_month:{month}",))
        except NoData:
            continue
        if r:
            reports[g] = json.loads(r["value"])
    return PlainTextResponse(hosts_month.markdown(reports, month), media_type="text/markdown; charset=utf-8")


@app.get("/v1/{game}/admin/hosts/month", tags=["owner"])
def host_month(request: Request, game: str, month: str | None = None, key: Key = Depends(require_owner)):
    """One game's hosting figures for a calendar month."""
    g, month = _game(game), _month(month)

    def build():
        r = _one(g, "SELECT value FROM meta WHERE key = %s", (f"hosts_month:{month}",))
        return {"game": g, "month": month, "report": json.loads(r["value"]) if r else None, "attribution": ATTRIBUTION}
    return answer(request, build)


@app.get("/v1/{game}/admin/updates", tags=["owner"])
def game_updates(request: Request, game: str, days: int = Query(14, ge=1, le=90), key: Key = Depends(require_owner)):
    """Game updates (updates.py): how fast servers moved, by hosting company, and servers and players after."""
    g = _game(game)

    def build():
        rep = _one(g, "SELECT value FROM meta WHERE key = 'updates_report'")
        return {"game": g, "summary": json.loads(rep["value"]) if rep else None, "attribution": ATTRIBUTION,
                "checks": _rows(g, """SELECT * FROM version_checks WHERE checked_at > now() - make_interval(days => %s)
                                      AND servers >= 5 ORDER BY checked_at DESC, servers DESC""", (days,))}
    return answer(request, build)


@app.get("/v1/admin/owned-servers", tags=["owner"])
def owned_servers(request: Request, key: Key = Depends(require_owner)):
    """Servers proved by their owners (owners.py), and how many codes are waiting."""
    return answer(request, lambda: {
        "servers": _rows("dayz", """SELECT o.game, o.server_id, a.steam_id::text, o.verified_at, o.recheck_since, o.recheck_why
                                    FROM owners.servers o JOIN owners.accounts a ON a.id = o.account_id ORDER BY o.verified_at DESC"""),
        "accounts": _one("dayz", "SELECT count(*) AS n FROM owners.accounts")["n"],
        "waiting": _one("dayz", "SELECT count(*) AS n FROM owners.claims WHERE expires_at > now()")["n"]}, cache=False)


@app.delete("/v1/admin/owned-servers/{game}/{server_id}", tags=["owner"])
def release_server(game: str, server_id: int, key: Key = Depends(require_owner)):
    """Take a server away from its owner (disputes)."""
    with _pool("dayz").connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM owners.servers WHERE game = %s AND server_id = %s", (_game(game), server_id))
        if cur.rowcount != 1:
            raise HTTPException(404, "Nobody owns this server")
    return {"released": True}


@app.get("/v1/admin/owner-pages", tags=["owner"])
def owner_pages_list(request: Request, limit: int = Query(50, ge=1, le=500), key: Key = Depends(require_owner)):
    """What owners wrote, latest change first, with who changed it."""
    return answer(request, lambda: {"pages": _rows("dayz", """
        SELECT p.game, p.server_id, p.content, p.version, p.updated_at, a.steam_id::text AS updated_by, p.hidden_at, p.hidden_why, b.name AS banner
        FROM owners.pages p LEFT JOIN owners.banners b USING (game, server_id) LEFT JOIN owners.accounts a ON a.id = p.updated_by ORDER BY p.updated_at DESC LIMIT %s""", (limit,))}, cache=False)


class HidePage(BaseModel):
    hidden: bool
    why: str | None = Field(None, max_length=300, description="shown to the owner")


@app.post("/v1/admin/owner-pages/{game}/{server_id}", tags=["owner"])
def hide_owner_page(game: str, server_id: int, body: HidePage, key: Key = Depends(require_owner)):
    """Take a page off the website, or put it back. Visitors may still get it for a minute, the banner for 10 (caches)."""
    with _pool("dayz").connection() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE owners.pages SET hidden_at = CASE WHEN %s THEN now() END, hidden_why = CASE WHEN %s THEN %s END
                       WHERE game = %s AND server_id = %s""", (body.hidden, body.hidden, body.why, _game(game), server_id))
        if cur.rowcount != 1:
            raise HTTPException(404, "No page for this server")
    return {"hidden": body.hidden}


@app.get("/v1/{game}/admin/wipes", tags=["owner"])
def wipe_results(request: Request, game: str, key: Key = Depends(require_owner)):
    """What wipes do for players (wipes.py): medians by weekday, time, how often servers wipe, and size."""
    g = _game(game)

    def build():
        rep = _one(g, "SELECT value FROM meta WHERE key = 'wipes_report'")
        return {"game": g, "summary": json.loads(rep["value"]) if rep else None, "attribution": ATTRIBUTION}
    return answer(request, build)


@app.get("/v1/dayz/admin/mod-hashes", tags=["owner"])
def mod_hashes(request: Request, key: Key = Depends(require_owner)):
    """Does the hash servers report for a mod change when the mod updates? See mod_versions.py."""
    def build():
        with _pool("dayz").connection() as conn:
            return mod_versions.report(conn, examples=50)
    return answer(request, build)


@app.get("/v1/{game}/admin/providers", tags=["owner"])
def providers(request: Request, game: str, key: Key = Depends(require_owner)):
    g = _game(game)
    return answer(request, lambda: {"game": g, "providers": _rows(g, """
        SELECT coalesce(i.provider, 'Other: ' || coalesce(i.as_name, '?')) AS provider, i.provider_kind AS kind,
               count(*) AS servers, coalesce(sum(c.players), 0) AS players
        FROM server_current c LEFT JOIN ip_info i ON i.ip = c.ip
        GROUP BY 1, 2 ORDER BY 4 DESC LIMIT 100""")})


def main() -> None:
    import uvicorn
    from .redact import setup_logging
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("API_PORT", "8080")),
                proxy_headers=True, forwarded_allow_ips="*", log_level="info", access_log=False)


if __name__ == "__main__":
    main()
