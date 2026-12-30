"""What owners write about their own server (hub #4): description, rules, links, wipe and restart times, style
tags and languages, and who else may edit it. Part of /v1/owner/..., see owner_api.py; proving a server: owners.py.

Owner text never mixes with what we measure. It is stored apart (owners.pages), served apart
(GET /v1/servers/{id}/page) and can't touch players, mods, trust or anything else in the feeds.

A page belongs to one owner: it goes when they give the server up, delete their account or somebody else proves
the server, and it isn't shown while the server has to be proved again. We can hide a page (hidden_at) without
deleting it; the owner can still edit it, but it stays hidden until we show it again.

Co-admins can edit the page, nothing else. The owner makes a link that works once, for INVITE_DAYS; whoever
opens it signs in with Steam and accepts. So nobody's Steam ID is stored before they agreed.

Everything is plain text. clean() is the only way in: it drops control and text-direction characters and
unknown fields, and only lets https links to real host names through. The website still has to escape it.

The banner is a picture the owner uploads (banners.py makes it small). Each upload gets a new random address, so a
changed one shows at once; a hidden one is gone once the caches (Cloudflare, then the browser) forget it, BANNER_SECONDS each.
"""
from __future__ import annotations

import datetime as dt
import re
import secrets
import unicodedata
import zoneinfo
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import banners, owner_api

router = APIRouter(prefix="/v1/owner", tags=["server owners"])
public_router = APIRouter()
BANNER_SECONDS = 300

DESCRIPTION, RULES, RULE = 3000, 30, 300          # characters, rules, characters per rule
MAX_ADMINS, MAX_INVITES, INVITE_DAYS = 10, 10, 7  # per server
STYLES = ("pve", "pvp", "pvpve", "roleplay", "vanilla", "modded", "hardcore", "beginner-friendly", "casual", "high-loot",
          "low-loot", "traders", "factions", "events", "survival", "building", "raiding", "no-raiding", "solo-friendly",
          "group-limit", "whitelist", "adults-only")
LANGUAGES = frozenset("ar bg cs da de el en es et fi fr he hi hr hu id it ja ko lt lv nl no pl pt ro ru sk sl sr sv "
                      "th tr uk vi zh".split())
CYCLES = ("none", "weekly", "biweekly", "monthly", "other")
LINKS = {"website": None, "store": None, "vote": None, "map": None,          # any host, or only these
         "discord": ("discord.gg", "discord.com"), "youtube": ("youtube.com", "youtu.be"), "twitch": ("twitch.tv",),
         "tiktok": ("tiktok.com",), "x": ("x.com", "twitter.com"), "facebook": ("facebook.com",), "steam": ("steamcommunity.com",)}
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")

SCHEMA = """
CREATE TABLE IF NOT EXISTS owners.pages (             -- what the owner wrote; gone with the ownership
    game       TEXT        NOT NULL,
    server_id  BIGINT      NOT NULL,
    content    JSONB       NOT NULL,
    version    INTEGER     NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by BIGINT      REFERENCES owners.accounts(id) ON DELETE SET NULL,
    hidden_at  TIMESTAMPTZ,                           -- hidden by us
    hidden_why TEXT,
    PRIMARY KEY (game, server_id),
    FOREIGN KEY (game, server_id) REFERENCES owners.servers (game, server_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS owners.admins (            -- may edit the page too
    game       TEXT        NOT NULL,
    server_id  BIGINT      NOT NULL,
    account_id BIGINT      NOT NULL REFERENCES owners.accounts(id) ON DELETE CASCADE,
    added_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (game, server_id, account_id),
    FOREIGN KEY (game, server_id) REFERENCES owners.servers (game, server_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS admins_account_idx ON owners.admins (account_id);
CREATE TABLE IF NOT EXISTS owners.invites (           -- links for co-admins, each works once
    token_hash TEXT        PRIMARY KEY,
    game       TEXT        NOT NULL,
    server_id  BIGINT      NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (game, server_id) REFERENCES owners.servers (game, server_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS invites_server_idx ON owners.invites (game, server_id);
CREATE TABLE IF NOT EXISTS owners.banners (
    game      TEXT   NOT NULL,
    server_id BIGINT NOT NULL,
    name      TEXT   NOT NULL UNIQUE,                 -- random, in the picture's address
    image     BYTEA  NOT NULL,                        -- WebP
    PRIMARY KEY (game, server_id),
    FOREIGN KEY (game, server_id) REFERENCES owners.pages (game, server_id) ON DELETE CASCADE
);
"""


# ---------------------------------------------------------------- checking what they wrote

class Bad(ValueError):
    """Something the owner has to change; the text is shown to them."""


def _text(v, what: str, longest: int, lines: bool = False) -> str:
    if not isinstance(v, str):
        raise Bad(f"{what} has to be text")
    v = unicodedata.normalize("NFC", v.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " "))
    if not lines:
        v = v.replace("\n", " ")
    # Cc: control characters. Cs: broken ones. The rest turn text around or are invisible (joiners stay, emoji need them)
    v = "".join(c for c in v if (c == "\n" and lines) or not (
        unicodedata.category(c) in ("Cc", "Cs") or c in "\u200b\u200e\u200f\u2028\u2029\u2060\ufeff"
        or "\u202a" <= c <= "\u202e" or "\u2066" <= c <= "\u2069"))
    v = re.sub(r"\n{3,}", "\n\n", v).strip()
    if len(v) > longest:
        raise Bad(f"{what} can have at most {longest} characters")
    return v


def _list(v, what: str, most: int) -> list:
    if not isinstance(v, list):
        raise Bad(f"{what} has to be a list")
    if len(v) > most:
        raise Bad(f"{what}: at most {most}")
    return v


def _dict(v, what: str) -> dict:
    if not isinstance(v, dict):
        raise Bad(f"{what} isn't in the right form")
    return v


def _pick(v, what: str, allowed, most: int) -> list[str]:
    out = list(dict.fromkeys(x for x in _list(v, what, 100) if isinstance(x, str) and x in allowed))
    if len(out) != len({str(x) for x in v}):
        raise Bad(f"{what}: only the ones on offer")
    if len(out) > most:
        raise Bad(f"{what}: at most {most}")
    return out


def link(kind: str, v) -> str:
    """An https link to a host name, of the right site for its kind."""
    wrong = Bad(f"The {kind} link has to be a full https:// address")
    if not isinstance(v, str) or len(v) > 300 or not v.strip().isprintable() or re.search(r"[\s\x00-\x20\x7f\\<>\"'`]", v.strip()):
        raise wrong
    try:
        u = urlsplit(v.strip())
        port = u.port
    except ValueError:
        raise wrong from None
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.username is not None or u.password is not None or port not in (None, 443) \
            or not host.isascii() or not _HOST.fullmatch(host):
        raise wrong
    sites = LINKS[kind]
    if sites and not any(host == s or host.endswith("." + s) for s in sites):
        raise Bad(f"The {kind} link has to go to {' or '.join(sites)}")
    return v.strip()


def _zone(v) -> str:
    if not isinstance(v, str) or v not in zoneinfo.available_timezones():
        raise Bad("Choose a time zone, like Europe/London")
    return v


def _wipe(v, now: dt.datetime) -> dict:
    v, out = _dict(v, "The wipe schedule"), {}
    if v.get("cycle") is not None:
        if v["cycle"] not in CYCLES:
            raise Bad(f"The wipe cycle has to be one of: {', '.join(CYCLES)}")
        out["cycle"] = v["cycle"]
    if v.get("next"):
        try:
            at = dt.datetime.fromisoformat(v["next"])
        except (TypeError, ValueError):
            raise Bad("The next wipe has to be a date and time") from None
        if at.tzinfo is None:
            raise Bad("The next wipe needs a time zone")
        if not now - dt.timedelta(days=1) < at < now + dt.timedelta(days=366):
            raise Bad("The next wipe has to be within the next year")
        out["next"] = at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if v.get("note") and (note := _text(v["note"], "The wipe note", 200)):
        out["note"] = note
    return out


def _restarts(v) -> dict:
    v = _dict(v, "The restart times")
    times = _list(v.get("times") or [], "Restart times", 24)
    if not times:
        return {}
    if not all(isinstance(t, str) and _TIME.fullmatch(t) for t in times):
        raise Bad("Restart times look like 06:00")
    return {"times": sorted(set(times)), "timezone": _zone(v.get("timezone"))}


def clean(doc: dict, now: dt.datetime) -> dict:
    """The page as we keep it: known fields only, empty ones left out. Raises Bad."""
    out = {
        "description": _text(doc.get("description") or "", "The description", DESCRIPTION, lines=True),
        "rules": [t for r in _list(doc.get("rules") or [], "Rules", RULES) if (t := _text(r, "A rule", RULE))],
        "links": {k: link(k, u) for k, u in _dict(doc.get("links") or {}, "Links").items() if k in LINKS and u},
        "wipe": _wipe(doc.get("wipe") or {}, now),
        "restarts": _restarts(doc.get("restarts") or {}),
        "styles": _pick(doc.get("styles") or [], "Styles", STYLES, 8),
        "languages": _pick(doc.get("languages") or [], "Languages", LANGUAGES, 6),
    }
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------- who may do what

def _role(cur, account: int, game: str, server_id: int) -> str:
    """'owner' or 'admin' of this server, else 404. Locks the ownership until the transaction ends, so nobody
    writes to a server that changes hands at the same moment."""
    cur.execute("SELECT account_id, recheck_since FROM owners.servers WHERE game = %s AND server_id = %s FOR UPDATE", (game, server_id))
    s = cur.fetchone()
    role = "owner" if s and s["account_id"] == account else None
    if s and role is None:
        cur.execute("SELECT 1 FROM owners.admins WHERE game = %s AND server_id = %s AND account_id = %s", (game, server_id, account))
        role = "admin" if cur.fetchone() else None
    if role is None:
        raise HTTPException(404, "Not one of your servers")
    if s["recheck_since"]:
        raise HTTPException(409, "This server has to be proved again first")
    return role


def _owner_only(cur, account: int, game: str, server_id: int) -> None:
    if _role(cur, account, game, server_id) != "owner":
        raise HTTPException(403, "Only the owner can do this")


def banner_url(name: str | None) -> str | None:
    return f"{owner_api.PUBLIC_URL}/v1/banners/{name}.webp" if name else None


def _edit_out(cur, role: str, game: str, server_id: int) -> dict:
    cur.execute("SELECT p.*, b.name AS banner FROM owners.pages p LEFT JOIN owners.banners b USING (game, server_id) WHERE game = %s AND server_id = %s",
                (game, server_id))
    r = cur.fetchone()
    return {"banner": banner_url(r["banner"]) if r else None, "role": role, "version": r["version"] if r else 0, "page": r["content"] if r else {},
            "updatedAt": r["updated_at"] if r else None, "hidden": bool(r and r["hidden_at"]), "hiddenWhy": r["hidden_why"] if r else None}


@router.get("/page-options", summary="What a page can hold: styles, languages, links and limits")
def options(request: Request):
    owner_api._limit(request, "me", 60)
    return owner_api._json({"styles": STYLES, "languages": sorted(LANGUAGES), "links": list(LINKS), "wipeCycles": CYCLES,
                            "limits": {"description": DESCRIPTION, "rules": RULES, "rule": RULE, "styles": 8, "languages": 6,
                                       "restartTimes": 24, "wipeNote": 200, "admins": MAX_ADMINS},
                            "banner": {"width": banners.WIDTH, "height": banners.HEIGHT, "minWidth": banners.MIN_WIDTH,
                                       "minHeight": banners.MIN_HEIGHT, "maxBytes": banners.MAX_UPLOAD}})


@router.get("/servers/{game}/{server_id}/page", summary="The page, for editing")
def get_page(request: Request, game: str, server_id: int):
    """`version` 0 and an empty `page`: nothing written yet. `role`: owner or admin."""
    account = owner_api._signed_in(request)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        role = _role(cur, account, game, server_id)
        return owner_api._json(_edit_out(cur, role, game, server_id))


class NewPage(BaseModel):
    version: int = Field(ge=0, description="the version you edited, from GET (0: none yet)")
    page: dict


@router.put("/servers/{game}/{server_id}/page", summary="Save the page")
def put_page(request: Request, game: str, server_id: int, body: NewPage):
    """Replaces the whole page; an empty one is allowed. 409 when somebody else saved since `version`: load it
    again, so that two people don't overwrite each other. 400 says what is wrong, in words for the owner."""
    account = owner_api._signed_in(request, change=True)
    owner_api._limit(request, "page", 20)
    try:
        content = clean(body.page, dt.datetime.now(dt.timezone.utc))
    except Bad as e:
        raise HTTPException(400, str(e)) from None
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        role = _role(cur, account, game, server_id)              # holds the lock, so the version can't change under us
        cur.execute("SELECT version FROM owners.pages WHERE game = %s AND server_id = %s", (game, server_id))
        old = cur.fetchone()
        if (old["version"] if old else 0) != body.version:
            raise HTTPException(409, "Somebody else changed this page in the meantime. Load it again before you save")
        cur.execute("""INSERT INTO owners.pages (game, server_id, content, updated_by) VALUES (%s, %s, %s, %s)
                       ON CONFLICT (game, server_id) DO UPDATE SET content = EXCLUDED.content, updated_by = EXCLUDED.updated_by,
                           updated_at = now(), version = owners.pages.version + 1""", (game, server_id, Jsonb(content), account))
        return owner_api._json(_edit_out(cur, role, game, server_id))


def _may_edit(account: int, game: str, server_id: int) -> None:
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        _role(cur, account, game, server_id)


def _keep_banner(account: int, game: str, server_id: int, image: bytes) -> dict:
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        role = _role(cur, account, game, server_id)
        # version stays: a banner doesn't get in the way of somebody who is editing the text
        cur.execute("""INSERT INTO owners.pages (game, server_id, content, version, updated_by) VALUES (%s, %s, '{}', 0, %s)
                       ON CONFLICT (game, server_id) DO UPDATE SET updated_at = now(), updated_by = EXCLUDED.updated_by""", (game, server_id, account))
        cur.execute("""INSERT INTO owners.banners (game, server_id, name, image) VALUES (%s, %s, %s, %s)
                       ON CONFLICT (game, server_id) DO UPDATE SET name = EXCLUDED.name, image = EXCLUDED.image""",
                    (game, server_id, secrets.token_hex(12), image))
        return _edit_out(cur, role, game, server_id)


@router.put("/servers/{game}/{server_id}/banner", summary="Upload a banner", openapi_extra={"requestBody": {
    "required": True, "content": {t: {"schema": {"type": "string", "format": "binary"}} for t in ("image/jpeg", "image/png", "image/webp")}}})
async def put_banner(request: Request, game: str, server_id: int):
    """The file itself as the body (`fetch(url, {method: 'PUT', body: file})`), at most 5 MB. It is cut to 4:1
    around the middle and becomes 1200 x 300. Answers like GET .../page, with the new address in `banner`."""
    account = await run_in_threadpool(owner_api._signed_in, request, True)
    owner_api._limit(request, "banner", 6)
    await run_in_threadpool(_may_edit, account, game, server_id)
    raw = bytearray()
    async for part in request.stream():                          # stop reading as soon as it is too much
        raw += part
        if len(raw) > banners.MAX_UPLOAD:
            raise HTTPException(413, "This file is too big: at most 5 MB")
    try:
        image = await run_in_threadpool(banners.make, bytes(raw))
    except banners.BadPicture as e:
        raise HTTPException(400, str(e)) from None
    return owner_api._json(await run_in_threadpool(_keep_banner, account, game, server_id, image))


@router.delete("/servers/{game}/{server_id}/banner", summary="Remove the banner")
def drop_banner(request: Request, game: str, server_id: int):
    account = owner_api._signed_in(request, change=True)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        role = _role(cur, account, game, server_id)
        cur.execute("DELETE FROM owners.banners WHERE game = %s AND server_id = %s", (game, server_id))
        if cur.rowcount:
            cur.execute("UPDATE owners.pages SET updated_at = now(), updated_by = %s WHERE game = %s AND server_id = %s", (account, game, server_id))
        return owner_api._json(_edit_out(cur, role, game, server_id))


# ---------------------------------------------------------------- co-admins

@router.get("/servers/{game}/{server_id}/admins", summary="Who else may edit the page (owner only)")
def list_admins(request: Request, game: str, server_id: int):
    account = owner_api._signed_in(request)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        _owner_only(cur, account, game, server_id)
        cur.execute("""SELECT a.steam_id::text AS "steamId", d.added_at AS "addedAt" FROM owners.admins d JOIN owners.accounts a ON a.id = d.account_id
                       WHERE d.game = %s AND d.server_id = %s ORDER BY d.added_at""", (game, server_id))
        admins = cur.fetchall()
        cur.execute("SELECT count(*) AS n FROM owners.invites WHERE game = %s AND server_id = %s AND expires_at > now()", (game, server_id))
        return owner_api._json({"admins": admins, "openInvites": cur.fetchone()["n"]})


@router.post("/servers/{game}/{server_id}/invites", summary="Make a link for a co-admin (owner only)")
def invite(request: Request, game: str, server_id: int):
    """`token` is shown once: put it in a link to a page of the website, which sends it to /invites/accept."""
    account = owner_api._signed_in(request, change=True)
    token = secrets.token_urlsafe(24)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        _owner_only(cur, account, game, server_id)
        cur.execute("DELETE FROM owners.invites WHERE expires_at <= now()")
        cur.execute("SELECT count(*) AS n FROM owners.invites WHERE game = %s AND server_id = %s", (game, server_id))
        if cur.fetchone()["n"] >= MAX_INVITES:
            raise HTTPException(409, f"At most {MAX_INVITES} open links per server")
        cur.execute("""INSERT INTO owners.invites (token_hash, game, server_id, expires_at)
                       VALUES (%s, %s, %s, now() + make_interval(days => %s)) RETURNING expires_at""",
                    (owner_api._hash(token), game, server_id, INVITE_DAYS))
        return owner_api._json({"token": token, "expiresAt": cur.fetchone()["expires_at"]})


@router.delete("/servers/{game}/{server_id}/invites", summary="Cancel all open links (owner only)")
def cancel_invites(request: Request, game: str, server_id: int):
    account = owner_api._signed_in(request, change=True)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        _owner_only(cur, account, game, server_id)
        cur.execute("DELETE FROM owners.invites WHERE game = %s AND server_id = %s", (game, server_id))
    return owner_api._json({"ok": True})


class Token(BaseModel):
    token: str = Field(min_length=10, max_length=100)


@router.post("/invites/look", summary="Which server a co-admin link is for")
def look_invite(request: Request, body: Token):
    """Changes nothing, so the page can ask "Help run <name>?" first. Works without signing in."""
    owner_api._limit(request, "invite", 20)
    with owner_api._db() as conn, conn.cursor() as cur:
        cur.execute("SELECT game, server_id FROM owners.invites WHERE token_hash = %s AND expires_at > now()", (owner_api._hash(body.token),))
        r = cur.fetchone()
    if r is None:
        raise HTTPException(404, "This link was used, cancelled or has expired")
    return owner_api._json(owner_api._with_servers([r])[0][1])


@router.post("/invites/accept", summary="Become a co-admin")
def accept(request: Request, body: Token):
    account = owner_api._signed_in(request, change=True)
    owner_api._limit(request, "invite", 20)
    gone = HTTPException(404, "This link was used, cancelled or has expired")
    key = owner_api._hash(body.token)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT game, server_id FROM owners.invites WHERE token_hash = %s AND expires_at > now()", (key,))
        r = cur.fetchone()
        if r is None:
            raise gone
        where = (r["game"], r["server_id"])
        cur.execute("SELECT account_id, recheck_since FROM owners.servers WHERE game = %s AND server_id = %s FOR UPDATE", where)
        s = cur.fetchone()
        if s is None or s["recheck_since"]:
            raise gone
        if s["account_id"] == account:
            raise HTTPException(409, "This server is already yours. Send the link to somebody else")
        cur.execute("SELECT count(*) AS n FROM owners.admins WHERE game = %s AND server_id = %s AND account_id <> %s", (*where, account))
        if cur.fetchone()["n"] >= MAX_ADMINS:
            raise HTTPException(409, f"At most {MAX_ADMINS} co-admins per server")
        cur.execute("DELETE FROM owners.invites WHERE token_hash = %s", (key,))
        if cur.rowcount != 1:                                    # somebody else was faster
            raise gone
        cur.execute("INSERT INTO owners.admins (game, server_id, account_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (*where, account))
    return owner_api._json({"ok": True, "game": r["game"], "id": r["server_id"]})


@router.delete("/servers/{game}/{server_id}/admins/{steam_id}", summary="Remove a co-admin, or stop being one")
def drop_admin(request: Request, game: str, server_id: int, steam_id: str):
    """The owner can remove anybody; a co-admin only themselves (`me` works as the Steam ID)."""
    account = owner_api._signed_in(request, change=True)
    with owner_api._db() as conn, conn.transaction(), conn.cursor() as cur:
        if steam_id == "me":                                     # always possible, also while the server has to be proved again
            who = account
        else:
            _owner_only(cur, account, game, server_id)
            cur.execute("SELECT id FROM owners.accounts WHERE steam_id::text = %s", (steam_id,))
            who = (cur.fetchone() or {"id": None})["id"]
        cur.execute("DELETE FROM owners.admins WHERE game = %s AND server_id = %s AND account_id = %s", (game, server_id, who))
        if cur.rowcount != 1:
            raise HTTPException(404, "No such co-admin")
    return owner_api._json({"ok": True})


# ---------------------------------------------------------------- for everybody

def public(game: str, server_id: int, now: dt.datetime) -> dict | None:
    """The page as visitors get it, or None: nothing written, hidden, or the server has to be proved again."""
    with owner_api._db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT p.content, p.updated_at, b.name FROM owners.pages p JOIN owners.servers o USING (game, server_id)
                       LEFT JOIN owners.banners b USING (game, server_id)
                       WHERE game = %s AND server_id = %s AND p.hidden_at IS NULL AND o.recheck_since IS NULL
                         AND (p.content <> '{}' OR b.name IS NOT NULL)""",
                    (game, server_id))
        r = cur.fetchone()
    if r is None:
        return None
    page = dict(r["content"])
    wipe = dict(page.get("wipe", {}))
    if wipe.get("next") and dt.datetime.fromisoformat(wipe["next"]) < now:      # over: say nothing rather than something old
        del wipe["next"]
        page["wipe"] = wipe
        if not wipe:
            del page["wipe"]
    return {**page, **({"banner": banner_url(r["name"])} if r["name"] else {}), "updatedAt": r["updated_at"]}


@public_router.get("/v1/banners/{name}.webp", tags=["launcher"], summary="A server's banner, 1200 x 300")
def banner(name: str):
    """The address comes from `banner` in /v1/servers/{id}/page."""
    with owner_api._db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT b.image FROM owners.banners b JOIN owners.pages p USING (game, server_id) JOIN owners.servers o USING (game, server_id)
                       WHERE b.name = %s AND p.hidden_at IS NULL AND o.recheck_since IS NULL""", (name,))
        r = cur.fetchone()
    if r is None:
        raise HTTPException(404, "No such banner", {"Cache-Control": "no-store"})
    return Response(bytes(r["image"]), media_type="image/webp", headers={
        "Cache-Control": f"public, max-age={BANNER_SECONDS}, s-maxage={BANNER_SECONDS}", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'", "Cross-Origin-Resource-Policy": "cross-origin"})


