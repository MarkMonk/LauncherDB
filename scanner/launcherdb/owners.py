"""Who runs which server (hub #3): owners sign in with Steam and prove a server is theirs.

The proof: we give the owner a short code (GH-7K2Q9) for one server; they put it in the server's name and
restart it. Only somebody who controls the server can do that. As soon as a check of any kind reads the
name with the code, the server is linked to their account and the code can go again. The owner can also
ask for an immediate look (owner_api.py), which asks the server itself.

A code belongs to one account and one server, so it is worth nothing to anybody who copies it from a name.
A newer proof wins: whoever can change the name now runs the server now, so a server has one owner.

A server has to be proved again (recheck_since, no longer counted as owned until then) when its address
probably went to somebody else: hosts.py found a new tenant there, or nothing was listed for GONE_DAYS.

Kept per account: the Steam ID and when it signed in. No name, e-mail or IP address. Sessions are stored
as hashes. Everything goes when the owner deletes the account (nightly backups keep it up to 30 days more).

Tables in the schema "owners", shared by all games. The API creates them (ensure); scanners only use them.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import secrets

from . import config, db

log = logging.getLogger(__name__)

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"      # nothing that is easily mistaken: no 0 O 1 I L U
CODE_LENGTH = 5
CLAIM_DAYS = 7
GONE_DAYS = 30
_CODE = re.compile(r"(?<![A-Z0-9])GH-?([" + CODE_ALPHABET + "]{" + str(CODE_LENGTH) + r"})(?![A-Z0-9])")

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS owners;
CREATE TABLE IF NOT EXISTS owners.accounts (
    id         BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    steam_id   BIGINT      NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS owners.sessions (
    token_hash TEXT        PRIMARY KEY,
    account_id BIGINT      NOT NULL REFERENCES owners.accounts(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS owners.nonces (            -- Steam sign-ins already used
    nonce   TEXT        PRIMARY KEY,
    used_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS owners.claims (            -- codes waiting to be seen in a server's name
    id         BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id BIGINT      NOT NULL REFERENCES owners.accounts(id) ON DELETE CASCADE,
    game       TEXT        NOT NULL,
    server_id  BIGINT      NOT NULL,
    code       TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    looked_at  TIMESTAMPTZ,                           -- last immediate look the owner asked for
    UNIQUE (account_id, game, server_id)
);
CREATE INDEX IF NOT EXISTS claims_server_idx ON owners.claims (game, server_id);
CREATE TABLE IF NOT EXISTS owners.servers (           -- proved: one owner per server
    game          TEXT        NOT NULL,
    server_id     BIGINT      NOT NULL,
    account_id    BIGINT      NOT NULL REFERENCES owners.accounts(id) ON DELETE CASCADE,
    verified_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    recheck_since TIMESTAMPTZ,                        -- has to be proved again
    recheck_why   TEXT,                               -- new_tenant / gone
    PRIMARY KEY (game, server_id)
);
CREATE INDEX IF NOT EXISTS owned_account_idx ON owners.servers (account_id);
"""


def ensure(conn) -> None:
    """Create the tables (API start-up). One at a time, in case two start together."""
    from . import owner_pages
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(727301)")
        cur.execute(SCHEMA)
        cur.execute(owner_pages.SCHEMA)


def new_code() -> str:
    return "GH-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def codes_in(name: str | None) -> set[str]:
    """Codes in a server name, in any case and with or without the dash."""
    return {"GH-" + m for m in _CODE.findall((name or "").upper())}


def prove(cur, claim_id: int) -> bool:
    """The claim's code was seen in its server's name: the server is theirs, whoever had it before."""
    cur.execute("DELETE FROM owners.claims WHERE id = %s AND expires_at > now() RETURNING account_id, game, server_id", (claim_id,))
    row = cur.fetchone()
    if row is None:
        return False
    account, game, server = (row[k] for k in ("account_id", "game", "server_id")) if isinstance(row, dict) else row
    # a new owner starts afresh: the old one's page, co-admins and invitations go with their ownership
    cur.execute("DELETE FROM owners.servers WHERE game = %s AND server_id = %s AND account_id <> %s", (game, server, account))
    cur.execute("DELETE FROM owners.admins WHERE game = %s AND server_id = %s AND account_id = %s", (game, server, account))
    cur.execute("""INSERT INTO owners.servers (game, server_id, account_id) VALUES (%s, %s, %s)
                   ON CONFLICT (game, server_id) DO UPDATE SET account_id = EXCLUDED.account_id, verified_at = now(),
                       recheck_since = NULL, recheck_why = NULL""", (game, server, account))
    return True


def _ready(cur) -> bool:
    cur.execute("SELECT to_regclass('owners.servers') IS NOT NULL")
    return cur.fetchone()[0]


def seen(conn, names) -> int:
    """After a check of any kind: (server id, name) as just read. Links servers whose code showed up.
    Never fails the check."""
    try:
        with conn.cursor() as cur:
            if not _ready(cur):
                conn.commit()
                return 0
            cur.execute("SELECT server_id, id, code FROM owners.claims WHERE game = %s AND expires_at > now()", (config.GAME,))
            waiting = cur.fetchall()
            n = 0
            if waiting:
                found = {sid: codes for sid, name in names if sid is not None and (codes := codes_in(name))}
                n = sum(prove(cur, claim) for sid, claim, code in waiting if code in found.get(sid, ()))
        conn.commit()
        if n:
            log.info("%d server(s) proved by their owner", n)
        return n
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Looking for owners' codes failed")
        return 0


def tidy(conn, now: dt.datetime) -> None:
    """Once a day, after hosts.py: owned servers whose address probably changed hands, and old rows."""
    day = now.date().isoformat()
    try:
        if db.meta_get(conn, "owners_day") == day:
            return
        with conn.cursor() as cur:
            if not _ready(cur):
                conn.commit()
                return
            cur.execute("""
                UPDATE owners.servers o SET recheck_since = now(), recheck_why = x.why
                FROM (SELECT o.server_id, CASE WHEN h.server_id IS NOT NULL THEN 'new_tenant' ELSE 'gone' END AS why
                      FROM owners.servers o LEFT JOIN servers s ON s.id = o.server_id
                      LEFT JOIN LATERAL (SELECT server_id FROM server_handovers h WHERE h.server_id = o.server_id
                                           AND h.kind = 'resold' AND h.date > (o.verified_at AT TIME ZONE 'UTC')::date LIMIT 1) h ON true
                      WHERE o.game = %(game)s AND o.recheck_since IS NULL
                        AND (h.server_id IS NOT NULL OR s.id IS NULL
                             OR (s.last_seen < %(now)s::timestamptz - make_interval(days => %(gone)s)
                                 AND o.verified_at < %(now)s::timestamptz - make_interval(days => %(gone)s)))) x
                WHERE o.game = %(game)s AND o.server_id = x.server_id""", {"game": config.GAME, "now": now, "gone": GONE_DAYS})
            n = cur.rowcount
            cur.execute("DELETE FROM owners.claims WHERE expires_at < now()")
            cur.execute("DELETE FROM owners.sessions WHERE expires_at < now()")
            cur.execute("DELETE FROM owners.nonces WHERE used_at < now() - interval '1 day'")
        db.meta_set(conn, "owners_day", day)
        if n:
            log.info("%d owned server(s) have to be proved again", n)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Tidying owners failed")
