"""Server owners' part of the API (/v1/owner/...): sign in with Steam, claim a server, prove it. See owners.py.

For the website only. It signs people in by sending them to /v1/owner/login; the answer is a cookie on this
address, which the browser sends along because www.gamehubdb.io and api.gamehubdb.io belong to the same site.
JavaScript never sees it. Requests that change something need the website's Origin, so no other page can make
a signed-in owner's browser do anything. Nothing here is cached.

Steam sign-in is OpenID 2.0. Steam asks for the password, we get back an answer naming the Steam ID, and
Steam itself is asked whether that answer is genuine. It must be for this address, fresh, unused, and belong
to the sign-in this browser started.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import a2s, config, owners

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/owner", tags=["server owners"])

PUBLIC_URL = os.environ.get("API_PUBLIC_URL", "https://api.gamehubdb.io").rstrip("/")
ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("OWNER_ORIGINS", "https://www.gamehubdb.io").split(",") if o.strip()]
STEAM = "https://steamcommunity.com/openid/login"
NS = "http://specs.openid.net/auth/2.0"
SESSION_COOKIE, STATE_COOKIE = "__Host-gh_owner", "__Host-gh_signin"
SESSION_DAYS = 30
NONCE_MINUTES = 10
MAX_CLAIMS, MAX_SERVERS = 10, 200         # per account
LOOK_EVERY = 15                           # seconds between immediate looks at one server
_STEAM_ID = re.compile(r"https://steamcommunity\.com/openid/id/(7656119\d{10})")
_ADDRESS = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})")

pool = None        # api._pool, set by api.py (which runs as __main__, so importing it here would load it twice)

_hits: dict[tuple[str, str], deque] = defaultdict(deque)
_hits_lock = threading.Lock()


def _limit(request: Request, what: str, per_minute: int) -> None:
    who = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    now = time.monotonic()
    with _hits_lock:
        if len(_hits) > 50_000:
            _hits.clear()
        q = _hits[(what, who)]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= per_minute:
            raise HTTPException(429, "Too many requests, try again in a minute", {"Retry-After": "60"})
        q.append(now)


def _db():
    return pool("dayz").connection()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _json(body, status: int = 200) -> JSONResponse:
    from fastapi.encoders import jsonable_encoder
    return JSONResponse(jsonable_encoder(body), status_code=status, headers={"Cache-Control": "no-store"})


def _account(request: Request) -> int | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with _db() as conn, conn.cursor() as cur:
        cur.execute("SELECT account_id FROM owners.sessions WHERE token_hash = %s AND expires_at > now()", (_hash(token),))
        row = cur.fetchone()
    return row["account_id"] if row else None


def _signed_in(request: Request, change: bool = False) -> int:
    if change and request.headers.get("origin", "").rstrip("/") not in ORIGINS:
        raise HTTPException(403, "Only the GameHub website can do this")
    _limit(request, "owner", 60)
    account = _account(request)
    if account is None:
        raise HTTPException(401, "Sign in with Steam first")
    return account


# ---------------------------------------------------------------- signing in

def _safe_next(path: str | None) -> str:
    """A path on our own website, never another address."""
    path = path or "/"
    return path if re.fullmatch(r"/(?![/\\])[\w\-./?=&%:~]*", path, re.A) and len(path) <= 300 else "/"


def _back(path: str, result: str) -> RedirectResponse:
    url = ORIGINS[0] + path + ("&" if "?" in path else "?") + "signin=" + result
    r = RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})
    r.delete_cookie(STATE_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return r


@router.get("/login", summary="Send the visitor here to sign in with Steam")
def login(request: Request, next: str = "/"):  # noqa: A002
    """`next`: the page (path) of the website to come back to. It gets `?signin=ok` or `?signin=failed`."""
    _limit(request, "login", 20)
    state = secrets.token_urlsafe(24)
    to = f"{PUBLIC_URL}/v1/owner/callback?state={state}"
    r = RedirectResponse(STEAM + "?" + urlencode({
        "openid.ns": NS, "openid.mode": "checkid_setup", "openid.return_to": to, "openid.realm": PUBLIC_URL,
        "openid.identity": NS + "/identifier_select", "openid.claimed_id": NS + "/identifier_select",
    }), 302, headers={"Cache-Control": "no-store"})
    r.set_cookie(STATE_COOKIE, f"{state}|{_safe_next(next)}", max_age=900, path="/", secure=True, httponly=True, samesite="lax")
    return r


def _ask_steam(params: dict[str, str]) -> bool:
    """Does Steam confirm this answer? It confirms each one once."""
    with httpx.Client(timeout=10, follow_redirects=False) as client:
        res = client.post(STEAM, data={**params, "openid.mode": "check_authentication"})
    return res.status_code == 200 and "is_valid:true" in res.text.splitlines()


def _steam_id(request: Request, state: str) -> int | None:
    """The Steam ID of a genuine answer, else None."""
    items = request.query_params.multi_items()
    p = dict(items)
    if len(p) != len(items):                             # a parameter twice: we and Steam could read different ones
        return None
    m = _STEAM_ID.fullmatch(p.get("openid.claimed_id", ""))
    signed = set(p.get("openid.signed", "").split(","))
    if not (m and p.get("openid.ns") == NS and p.get("openid.mode") == "id_res" and p.get("openid.op_endpoint") == STEAM
            and p.get("openid.identity") == p["openid.claimed_id"]
            and p.get("openid.return_to") == f"{PUBLIC_URL}/v1/owner/callback?state={state}"
            and {"op_endpoint", "claimed_id", "identity", "return_to", "response_nonce", "assoc_handle"} <= signed):
        return None
    nonce = p.get("openid.response_nonce", "")
    try:
        made = dt.datetime.strptime(nonce[:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    if len(nonce) > 255 or abs(dt.datetime.now(dt.timezone.utc) - made) > dt.timedelta(minutes=NONCE_MINUTES):
        return None
    if not _ask_steam({k: v for k, v in p.items() if k.startswith("openid.")}):
        return None
    with _db() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO owners.nonces (nonce) VALUES (%s) ON CONFLICT DO NOTHING", (nonce,))
        if cur.rowcount != 1:
            return None
    return int(m.group(1))


@router.get("/callback", include_in_schema=False)
def callback(request: Request):
    _limit(request, "login", 20)
    state, _, path = request.cookies.get(STATE_COOKIE, "").partition("|")
    path = _safe_next(path)
    if not state or not secrets.compare_digest(state.encode(), request.query_params.get("state", "").encode()):
        return _back(path, "failed")
    try:
        steam_id = _steam_id(request, state)
    except httpx.HTTPError as e:
        log.warning("Steam didn't answer a sign-in check: %s", type(e).__name__)
        steam_id = None
    if steam_id is None:
        return _back(path, "failed")
    token = secrets.token_urlsafe(32)
    with _db() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("""INSERT INTO owners.accounts (steam_id) VALUES (%s)
                       ON CONFLICT (steam_id) DO UPDATE SET last_login = now() RETURNING id""", (steam_id,))
        account = cur.fetchone()["id"]
        cur.execute("INSERT INTO owners.sessions (token_hash, account_id, expires_at) VALUES (%s, %s, now() + make_interval(days => %s))",
                    (_hash(token), account, SESSION_DAYS))
    r = _back(path, "ok")
    r.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, path="/", secure=True, httponly=True, samesite="lax")
    return r


@router.post("/logout")
def logout(request: Request):
    _signed_in(request, change=True)
    with _db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM owners.sessions WHERE token_hash = %s", (_hash(request.cookies[SESSION_COOKIE]),))
    r = _json({"signedIn": False})
    r.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return r


# ---------------------------------------------------------------- servers

def _servers(game: str, ids: list[int]) -> dict[int, dict]:
    with pool(game).connection() as conn, conn.cursor() as cur:
        cur.execute("""SELECT s.id, s.current_name AS name, host(s.ip) AS ip, s.query_port, s.game_port, s.last_seen,
                              c.server_id IS NOT NULL AND (c.trust_score IS NULL OR c.trust_score >= 50) AS listed
                       FROM servers s LEFT JOIN server_current c ON c.server_id = s.id WHERE s.id = ANY(%s)""", (ids,))
        return {r["id"]: r for r in cur.fetchall()}


def _out(game: str, server_id: int, s: dict | None) -> dict:
    return {"game": game, "id": server_id, "name": s["name"] if s else None,
            "address": f"{s['ip']}:{s['game_port'] or s['query_port']}" if s else None,
            "lastSeen": s["last_seen"] if s else None, "listed": bool(s and s["listed"])}


def _with_servers(rows: list[dict]) -> list[tuple[dict, dict]]:
    by_game = defaultdict(list)
    for r in rows:
        by_game[r["game"]].append(r["server_id"])
    found = {g: _servers(g, ids) for g, ids in by_game.items() if g in config.GAMES}
    return [(r, _out(r["game"], r["server_id"], found.get(r["game"], {}).get(r["server_id"]))) for r in rows]


def _claim_out(r: dict, server: dict) -> dict:
    return {"id": r["id"], "code": r["code"], "createdAt": r["created_at"], "expiresAt": r["expires_at"], "server": server,
            # SCUM and ARK servers can't be asked directly: their names come with the game's own list
            "canLookNow": r["game"] not in ("scum", "asa")}


@router.get("/me", summary="Who is signed in, their servers and open codes")
def me(request: Request):
    """`signedIn: false` when nobody is. `servers`: proved ones; `recheck` is null, or why a server has to be
    proved again (`new_tenant`, `gone`): until then it doesn't count as theirs. `claims`: codes still waiting.
    `coAdminOf`: servers of others whose page they may edit (owner_pages.py)."""
    _limit(request, "me", 60)
    account = _account(request)
    if account is None:
        return _json({"signedIn": False})
    with _db() as conn, conn.cursor() as cur:
        cur.execute("SELECT steam_id FROM owners.accounts WHERE id = %s", (account,))
        steam_id = cur.fetchone()["steam_id"]
        cur.execute("SELECT game, server_id, verified_at, recheck_why FROM owners.servers WHERE account_id = %s ORDER BY verified_at", (account,))
        owned = cur.fetchall()
        cur.execute("SELECT * FROM owners.claims WHERE account_id = %s AND expires_at > now() ORDER BY created_at", (account,))
        claims = cur.fetchall()
        cur.execute("""SELECT d.game, d.server_id, d.added_at FROM owners.admins d JOIN owners.servers o USING (game, server_id)
                       WHERE d.account_id = %s AND o.recheck_since IS NULL ORDER BY d.added_at""", (account,))
        helping = cur.fetchall()
    return _json({"signedIn": True, "steamId": str(steam_id),
                  "servers": [{**s, "verifiedAt": r["verified_at"], "recheck": r["recheck_why"]} for r, s in _with_servers(owned)],
                  "claims": [_claim_out(r, s) for r, s in _with_servers(claims)],
                  "coAdminOf": [{**s, "addedAt": r["added_at"]} for r, s in _with_servers(helping)]})


class NewClaim(BaseModel):
    game: str = Field(max_length=10)
    address: str = Field(max_length=30, description="ip:port, the address players join or the query port")


@router.post("/claims", summary="Get a code for a server")
def claim(request: Request, body: NewClaim):
    """Asking again for the same server gives the same code while it is valid (7 days)."""
    account = _signed_in(request, change=True)
    _limit(request, "claim", 10)
    game = body.game.strip().lower()
    m = _ADDRESS.fullmatch(body.address.strip())
    if game not in config.GAMES or not m or any(int(x) > 255 for x in m[1].split(".")) or not 0 < int(m[2]) < 65536:
        raise HTTPException(400, "Give the game and the server's address, like 1.2.3.4:2302")
    with pool(game).connection() as conn, conn.cursor() as cur:
        # the listed one first, then by game port: some hosts use one server's query port as another's game port
        cur.execute("""SELECT s.id FROM servers s LEFT JOIN server_current c ON c.server_id = s.id
                       WHERE s.ip = %(ip)s::inet AND (s.game_port = %(p)s OR s.query_port = %(p)s) AND s.last_seen > now() - interval '7 days'
                       ORDER BY s.game_port IS NOT DISTINCT FROM %(p)s DESC, c.server_id IS NULL, s.last_seen DESC LIMIT 1""",
                    {"ip": m[1], "p": int(m[2])})
        row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "We haven't seen a server at this address in the last 7 days")
    sid = row["id"]
    with _db() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT 1 FROM owners.accounts WHERE id = %s FOR UPDATE", (account,))
        cur.execute("SELECT 1 FROM owners.servers WHERE game = %s AND server_id = %s AND account_id = %s AND recheck_since IS NULL", (game, sid, account))
        if cur.fetchone():
            raise HTTPException(409, "This server is already yours")
        cur.execute("DELETE FROM owners.claims WHERE account_id = %s AND expires_at <= now()", (account,))
        cur.execute("""SELECT (SELECT count(*) FROM owners.claims WHERE account_id = %s AND (game, server_id) <> (%s, %s)) AS claims,
                              (SELECT count(*) FROM owners.servers WHERE account_id = %s) AS servers""", (account, game, sid, account))
        n = cur.fetchone()
        if n["claims"] >= MAX_CLAIMS or n["servers"] >= MAX_SERVERS:
            raise HTTPException(409, f"At most {MAX_CLAIMS} open codes and {MAX_SERVERS} servers per account")
        cur.execute("""INSERT INTO owners.claims (account_id, game, server_id, code, expires_at)
                       VALUES (%s, %s, %s, %s, now() + make_interval(days => %s))
                       ON CONFLICT (account_id, game, server_id) DO UPDATE SET code = owners.claims.code RETURNING *""",
                    (account, game, sid, owners.new_code(), owners.CLAIM_DAYS))
        r = cur.fetchone()
    return _json(_claim_out(r, _with_servers([r])[0][1]))


def _own_claim(cur, account: int, claim_id: int) -> dict:
    cur.execute("SELECT * FROM owners.claims WHERE id = %s AND account_id = %s AND expires_at > now()", (claim_id, account))
    r = cur.fetchone()
    if r is None:
        raise HTTPException(404, "No such code: it was used, given up or has expired")
    return r


@router.post("/claims/{claim_id}/look", summary="Look at the server's name now")
def look(request: Request, claim_id: int):
    """Asks the server itself. `proved`: done, the server is theirs. Otherwise `why`: `no_code` (with the `name`
    we got), `no_answer` (still starting, or offline), or `wait` (SCUM and ARK: found by the next regular check,
    every 30 minutes). Without this call codes are found by our regular checks as well."""
    account = _signed_in(request, change=True)
    with _db() as conn, conn.cursor() as cur:
        c = _own_claim(cur, account, claim_id)
        if c["game"] in ("scum", "asa"):
            return _json({"proved": False, "why": "wait"})
        cur.execute("""UPDATE owners.claims SET looked_at = now() WHERE id = %s
                       AND (looked_at IS NULL OR looked_at < now() - make_interval(secs => %s))""", (claim_id, LOOK_EVERY))
        if cur.rowcount != 1:
            raise HTTPException(429, f"Try again in {LOOK_EVERY} seconds", {"Retry-After": str(LOOK_EVERY)})
    s = _servers(c["game"], [c["server_id"]]).get(c["server_id"])
    if s is None:
        raise HTTPException(404, "We no longer know this server")
    try:
        name = asyncio.run(a2s.query_info(s["ip"], s["query_port"], 3)).name
    except Exception:  # noqa: BLE001 - offline, starting or not answering
        return _json({"proved": False, "why": "no_answer"})
    if c["code"] not in owners.codes_in(name):
        return _json({"proved": False, "why": "no_code", "name": name})
    with _db() as conn, conn.transaction(), conn.cursor() as cur:
        owners.prove(cur, claim_id)
    log.info("A server was proved by its owner (%s)", c["game"])
    return _json({"proved": True})


@router.delete("/claims/{claim_id}", summary="Give up a code")
def drop_claim(request: Request, claim_id: int):
    account = _signed_in(request, change=True)
    with _db() as conn, conn.cursor() as cur:
        _own_claim(cur, account, claim_id)
        cur.execute("DELETE FROM owners.claims WHERE id = %s", (claim_id,))
    return _json({"ok": True})


@router.delete("/servers/{game}/{server_id}", summary="Stop being the owner of a server")
def drop_server(request: Request, game: str, server_id: int):
    account = _signed_in(request, change=True)
    with _db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM owners.servers WHERE game = %s AND server_id = %s AND account_id = %s", (game, server_id, account))
        if cur.rowcount != 1:
            raise HTTPException(404, "Not one of your servers")
    return _json({"ok": True})


@router.delete("/me", summary="Delete the account with everything we keep about it")
def delete_account(request: Request):
    account = _signed_in(request, change=True)
    with _db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM owners.accounts WHERE id = %s", (account,))
    r = _json({"signedIn": False})
    r.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return r
