"""Registered address blocks (RDAP), to name resellers inside big datacentres.

IP addresses are handed out in consecutive blocks, and the regional registries (RIPE, ARIN,
APNIC, LACNIC, AFRINIC) publish who holds each one. When a datacentre leases a block to a
customer, that customer often gets its own sub-record, so the block holder can name a game
host that the network owner (IPinfo ASN) hides.

One lookup covers a whole block: results are cached in `ip_blocks`, and any IP inside a
cached block reuses it. Registries rate-limit, so lookups are capped per run
(RDAP_MAX_PER_RUN), run with low concurrency, and a registry that answers 429 is skipped for
the rest of the run. The registry for each IP comes from IANA's bootstrap file.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import logging
import re

import httpx

from . import config

log = logging.getLogger(__name__)

BOOTSTRAP = {4: "https://data.iana.org/rdap/ipv4.json", 6: "https://data.iana.org/rdap/ipv6.json"}


# ---------------------------------------------------------------- parsing

def _vcard_fn(entity: dict) -> str | None:
    card = entity.get("vcardArray")
    if not (isinstance(card, list) and len(card) > 1 and isinstance(card[1], list)):
        return None
    for prop in card[1]:
        if isinstance(prop, list) and len(prop) >= 4 and prop[0] == "fn":
            value = prop[3]
            return value.strip() if isinstance(value, str) and value.strip() else None
    return None


def _walk_entities(entities):
    for e in entities or []:
        if isinstance(e, dict):
            yield e
            yield from _walk_entities(e.get("entities"))


_HANDLE_LIKE = re.compile(r"(^|[-_])(mnt|role|org)([-_]|$)|^ip-ripe$|^lir-|-mnt$|^mnt-", re.I)


def looks_like_handle(name: str | None) -> bool:
    """RIPE often names a maintainer object (e.g. 'MNT-NETART', 'IP-RIPE') instead of a company."""
    return bool(name) and (_HANDLE_LIKE.search(name) is not None or (" " not in name and name.isupper() and "-" in name))


def _holder(obj: dict) -> str | None:
    """Name of the block holder: the registrant entity, else an org-like entity."""
    ents = list(_walk_entities(obj.get("entities")))
    for e in ents:
        if "registrant" in (e.get("roles") or []):
            name = _vcard_fn(e)
            if name:
                return name
    for e in ents:  # some registries only list the org under another role
        roles = set(e.get("roles") or [])
        if roles & {"administrative", "technical", "abuse", "noc"}:
            continue
        name = _vcard_fn(e)
        if name:
            return name
    return None


def _descr(obj: dict) -> str | None:
    lines = []
    for r in obj.get("remarks") or []:
        if not isinstance(r, dict):
            continue
        title = (r.get("title") or "").lower()
        if title in ("description", "descr", ""):
            lines += [d for d in (r.get("description") or []) if isinstance(d, str)]
    text = " | ".join(line.strip() for line in lines[:3] if line.strip())
    return text[:300] or None


def _cidr(obj: dict) -> str | None:
    for c in obj.get("cidr0_cidrs") or []:
        prefix = c.get("v4prefix") or c.get("v6prefix")
        if prefix and c.get("length") is not None:
            return f"{prefix}/{c['length']}"
    try:
        nets = list(ipaddress.summarize_address_range(ipaddress.ip_address(obj["startAddress"]),
                                                      ipaddress.ip_address(obj["endAddress"])))
        return str(nets[0]) if len(nets) == 1 else None
    except (KeyError, ValueError, TypeError):
        return None


def parse(obj: dict, registry: str) -> dict | None:
    start, end = obj.get("startAddress"), obj.get("endAddress")
    if not start or not end:
        return None
    return {
        "handle": obj.get("handle") or f"{start}-{end}",
        "registry": registry,
        "start_ip": start,
        "end_ip": end,
        "cidr": _cidr(obj),
        "netname": obj.get("name"),
        "org_name": (None if looks_like_handle(_holder(obj)) else _holder(obj)),
        "descr": _descr(obj),
        "country": obj.get("country"),
        "parent_handle": obj.get("parentHandle"),
    }


# ---------------------------------------------------------------- bootstrap

def bootstrap_table(doc: dict) -> list[tuple[ipaddress._BaseNetwork, str]]:
    table = []
    for prefixes, urls in doc.get("services") or []:
        https = [u for u in urls if u.startswith("https://")] or urls
        base = https[0] if https else None
        if not base:
            continue
        for p in prefixes:
            try:
                table.append((ipaddress.ip_network(p), base if base.endswith("/") else base + "/"))
            except ValueError:
                pass
    table.sort(key=lambda t: -t[0].prefixlen)   # most specific first
    return table


def base_for(ip: str, table) -> str | None:
    addr = ipaddress.ip_address(ip)
    for net, base in table:
        if addr.version == net.version and addr in net:
            return base
    return None


async def _load_bootstrap(client: httpx.AsyncClient) -> list:
    table = []
    for url in BOOTSTRAP.values():
        r = await client.get(url, timeout=30)
        r.raise_for_status()
        table += bootstrap_table(r.json())
    return table


async def _fetch(client: httpx.AsyncClient, base: str, ip: str) -> tuple[int, dict | None]:
    r = await client.get(f"{base}ip/{ip}", timeout=20, follow_redirects=True,
                         headers={"Accept": "application/rdap+json"})
    if r.status_code != 200:
        return r.status_code, None
    return 200, r.json()


# ---------------------------------------------------------------- database

def _todo(conn, ips: set[str]) -> list[str]:
    """IPs with no fresh block, and not inside any cached block."""
    if not ips:
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT host(i.ip) FROM ip_info i
            WHERE i.ip = ANY(%s::inet[])
              AND (i.block_looked_up_at IS NULL OR i.block_looked_up_at < now() - %s * interval '1 day')
            """,
            (list(ips), config.RDAP_REFRESH_DAYS),
        )
        return sorted(r[0] for r in cur.fetchall())


def _attach_cached(conn, ips: list[str]) -> list[str]:
    """Point IPs at a fresh cached block that already contains them. Returns the rest."""
    if not ips:
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ip_info i SET block_handle = sub.handle, block_looked_up_at = now()
            FROM (
                SELECT x.ip, (
                    SELECT b.handle FROM ip_blocks b
                    WHERE b.start_ip <= x.ip AND b.end_ip >= x.ip
                      AND family(b.start_ip) = family(x.ip)
                      AND b.looked_up_at > now() - %s * interval '1 day'
                    ORDER BY b.end_ip - b.start_ip LIMIT 1        -- most specific block
                ) AS handle
                FROM ip_info x WHERE x.ip = ANY(%s::inet[])
            ) sub
            WHERE i.ip = sub.ip AND sub.handle IS NOT NULL
            RETURNING host(i.ip)
            """,
            (config.RDAP_REFRESH_DAYS, ips),
        )
        done = {r[0] for r in cur.fetchall()}
    conn.commit()
    return [ip for ip in ips if ip not in done]


def _store(conn, ip: str, block: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ip_blocks (handle, registry, start_ip, end_ip, cidr, netname, org_name, descr,
                                   country, parent_handle, looked_up_at)
            VALUES (%(handle)s, %(registry)s, %(start_ip)s, %(end_ip)s, %(cidr)s, %(netname)s,
                    %(org_name)s, %(descr)s, %(country)s, %(parent_handle)s, now())
            ON CONFLICT (handle) DO UPDATE SET
                registry = EXCLUDED.registry, start_ip = EXCLUDED.start_ip, end_ip = EXCLUDED.end_ip,
                cidr = EXCLUDED.cidr, netname = EXCLUDED.netname, org_name = EXCLUDED.org_name,
                descr = EXCLUDED.descr, country = EXCLUDED.country,
                parent_handle = EXCLUDED.parent_handle, looked_up_at = now()
            """,
            block,
        )
        cur.execute("UPDATE ip_info SET block_handle = %s, block_looked_up_at = now() WHERE ip = %s::inet",
                    (block["handle"], ip))
    conn.commit()


def _mark_tried(conn, ip: str) -> None:
    """Remember a lookup that found nothing, so it isn't retried every run."""
    with conn.cursor() as cur:
        cur.execute("UPDATE ip_info SET block_looked_up_at = now() WHERE ip = %s::inet", (ip,))
    conn.commit()


async def enrich(conn, client: httpx.AsyncClient, ips: set[str]) -> dict:
    """Look up registered blocks for IPs that need one. Returns counts."""
    out = {"looked_up": 0, "from_cache": 0, "not_found": 0, "skipped_rate_limited": 0}
    if not config.RDAP_ENABLED:
        return out
    todo = _todo(conn, ips)
    if not todo:
        return out
    rest = _attach_cached(conn, todo)
    out["from_cache"] = len(todo) - len(rest)
    if not rest:
        return out

    table = await _load_bootstrap(client)
    blocked: set[str] = set()       # registries that rate-limited us this run
    budget = config.RDAP_MAX_PER_RUN
    sem = asyncio.Semaphore(config.RDAP_CONCURRENCY)
    lock = asyncio.Lock()           # one DB writer at a time

    async def one(ip: str):
        nonlocal budget
        base = base_for(ip, table)
        if not base or base in blocked:
            out["skipped_rate_limited"] += base in blocked
            return
        async with sem:
            # an earlier lookup in this run may already have cached a block containing this IP
            async with lock:
                if not _attach_cached(conn, [ip]):
                    out["from_cache"] += 1
                    return
                if budget <= 0:
                    return
                budget -= 1
            try:
                status, obj = await _fetch(client, base, ip)
            except Exception:  # noqa: BLE001
                return
            await asyncio.sleep(config.RDAP_DELAY)
        async with lock:
            if status == 429:
                if base not in blocked:
                    log.warning("RDAP: %s is rate-limiting; skipping it for the rest of this run", base)
                blocked.add(base)
                out["skipped_rate_limited"] += 1
                return
            block = parse(obj, base) if obj else None
            if block:
                _store(conn, ip, block)
                out["looked_up"] += 1
            else:
                _mark_tried(conn, ip)
                out["not_found"] += 1

    # sorted IPs: neighbours sit in the same block, so the cache catches most of them
    await asyncio.gather(*(one(ip) for ip in rest))
    log.info("RDAP block lookups: %s", out)
    return out


def clean_holders(conn) -> int:
    """Clear stored holder names that are really maintainer handles (after a parser change)."""
    with conn.cursor() as cur:
        cur.execute("SELECT handle, org_name FROM ip_blocks WHERE org_name IS NOT NULL")
        bad = [(h,) for h, name in cur.fetchall() if looks_like_handle(name)]
        cur.executemany("UPDATE ip_blocks SET org_name = NULL WHERE handle = %s", bad)
    conn.commit()
    return len(bad)
