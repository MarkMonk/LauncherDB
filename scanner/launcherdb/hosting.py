"""Who hosts each server: network owner (IPinfo Lite), reverse DNS name and a provider name.

Each IP is looked up once and cached in `ip_info` for IPINFO_REFRESH_DAYS. The network owner
says who runs the network. Big game hosts with their own network show up by name, but
resellers renting space in a datacentre show up as that datacentre. The reverse DNS name often
names the actual host, so it is checked first.

Needs IPINFO_TOKEN (free IPinfo Lite token). Without it the lookup is skipped. IPinfo Lite
data is CC BY-SA 4.0: any public page that shows it must credit IPinfo.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import socket

import httpx

from . import config

log = logging.getLogger(__name__)

# (pattern on reverse DNS name / network domain / network name, provider, kind)
# Game-server hosts first: a reseller's own hostname beats the datacentre it rents from.
PROVIDERS = [
    (r"nitrado", "Nitrado", "game_host"),
    (r"host ?havoc", "Host Havoc", "game_host"),
    (r"gtx ?gaming", "GTXGaming", "game_host"),
    (r"g-?portal", "G-Portal", "game_host"),
    (r"survival ?servers", "Survival Servers", "game_host"),
    (r"ping ?perfect", "Pingperfect", "game_host"),
    (r"shockbyte", "Shockbyte", "game_host"),
    (r"4netplayers", "4Netplayers", "game_host"),
    (r"streamline-?servers", "Streamline Servers", "game_host"),
    (r"citadel ?servers", "Citadel Servers", "game_host"),
    (r"gameservers\.com", "GameServers.com", "game_host"),
    (r"bisect ?hosting", "BisectHosting", "game_host"),
    (r"zap-?hosting", "ZAP-Hosting", "game_host"),
    (r"low\.ms", "LOW.MS", "game_host"),
    (r"fragnet", "Fragnet", "game_host"),
    (r"server\.pro\b", "Server.pro", "game_host"),
    # Named from registered address blocks (RDAP), 9 Dec 2026
    (r"pebblehost", "PebbleHost", "game_host"),
    (r"deinserverhost", "DeinServerHost", "game_host"),
    (r"fakaheda", "Fakaheda", "game_host"),
    (r"dedigame|dedicated gaming", "Dedicated Gaming", "game_host"),
    (r"vykix|rackfps|limitbravity", "VYKIX / RackFPS", "game_host"),
    (r"pservers|power-servers", "PSERVERS", "game_host"),
    (r"kairos", "Kairos", "datacentre"),
    (r"arkcore", "ARKCORE", "datacentre"),
    (r"unesty", "Unesty", "datacentre"),
    (r"nucore", "NUCORE", "datacentre"),
    (r"\bovh", "OVHcloud", "datacentre"),
    (r"hetzner", "Hetzner", "datacentre"),
    (r"contabo", "Contabo", "datacentre"),
    (r"amazon|\baws\b", "Amazon AWS", "datacentre"),
    (r"google", "Google Cloud", "datacentre"),
    (r"microsoft|azure", "Microsoft Azure", "datacentre"),
    (r"digitalocean", "DigitalOcean", "datacentre"),
    (r"vultr|choopa|constant\.com", "Vultr", "datacentre"),
    (r"linode|akamai", "Akamai (Linode)", "datacentre"),
    (r"hostinger", "Hostinger", "datacentre"),
    (r"ionos|1and1", "IONOS", "datacentre"),
    (r"leaseweb", "Leaseweb", "datacentre"),
    (r"datapacket|cdn77", "DataPacket", "datacentre"),
    (r"selectel", "Selectel", "datacentre"),
    (r"timeweb", "Timeweb", "datacentre"),
    (r"aeza", "Aeza", "datacentre"),
    (r"oracle", "Oracle Cloud", "datacentre"),
    (r"scaleway|online\.net", "Scaleway", "datacentre"),
]
_RULES = [(re.compile(p, re.I), name, kind) for p, name, kind in PROVIDERS]


def provider_for(ptr: str | None, as_domain: str | None, as_name: str | None,
                 block_org: str | None = None, block_netname: str | None = None,
                 block_descr: str | None = None) -> tuple[str | None, str | None]:
    """(provider, kind), checking the most specific source first: reverse DNS name, then the
    registered block (holder, netname, description), then the network domain and name."""
    for text in (ptr, block_org, block_netname, block_descr, as_domain, as_name):
        if not text:
            continue
        for rx, name, kind in _RULES:
            if rx.search(text):
                return name, kind
    return None, None


async def _ipinfo(client: httpx.AsyncClient, ip: str) -> dict | None:
    r = await client.get(f"https://api.ipinfo.io/lite/{ip}", params={"token": config.IPINFO_TOKEN},
                         timeout=10)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return r.json()


async def _ptr(ip: str) -> str | None:
    loop = asyncio.get_running_loop()
    try:
        host, _ = await asyncio.wait_for(
            loop.getnameinfo((ip, 0), socket.NI_NAMEREQD), config.PTR_TIMEOUT)
        return host.lower()
    except Exception:  # noqa: BLE001 - no reverse name, or timeout
        return None


def _stale_ips(conn, ips: set[str]) -> list[str]:
    if not ips:
        return []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT host(ip) FROM ip_info WHERE ip = ANY(%s::inet[]) AND looked_up_at > now() - %s * interval '1 day'",
            (list(ips), config.IPINFO_REFRESH_DAYS),
        )
        fresh = {r[0] for r in cur.fetchall()}
    return sorted(ips - fresh)


async def enrich(conn, client: httpx.AsyncClient, ips: set[str]) -> int:
    """Look up IPs that are new or stale in ip_info. Returns how many were stored."""
    if not config.IPINFO_TOKEN:
        return 0
    todo = _stale_ips(conn, ips)[: config.IPINFO_MAX_PER_RUN]
    if not todo:
        return 0
    log.info("Looking up hosting for %d IPs", len(todo))
    sem = asyncio.Semaphore(config.IPINFO_CONCURRENCY)
    rows = []
    failures = 0

    async def one(ip: str):
        nonlocal failures
        async with sem:
            try:
                info = await _ipinfo(client, ip)
            except Exception:  # noqa: BLE001
                failures += 1
                return
            ptr = await _ptr(ip)
        asn = info.get("asn")
        asn_num = int(asn[2:]) if isinstance(asn, str) and asn[2:].isdigit() else None
        provider, kind = provider_for(ptr, info.get("as_domain"), info.get("as_name"))
        rows.append((ip, asn_num, info.get("as_name"), info.get("as_domain"), info.get("country_code"),
                     ptr, provider, kind))

    await asyncio.gather(*(one(ip) for ip in todo))
    if failures:
        log.warning("Hosting lookup failed for %d of %d IPs", failures, len(todo))
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO ip_info (ip, asn, as_name, as_domain, country, ptr, provider, provider_kind, looked_up_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (ip) DO UPDATE SET
                asn = EXCLUDED.asn, as_name = EXCLUDED.as_name, as_domain = EXCLUDED.as_domain,
                country = EXCLUDED.country, ptr = EXCLUDED.ptr, provider = EXCLUDED.provider,
                provider_kind = EXCLUDED.provider_kind, looked_up_at = now()
            """,
            rows,
        )
    conn.commit()
    return len(rows)


def remap(conn) -> int:
    """Re-apply the provider table to stored lookups (after PROVIDERS changes)."""
    with conn.cursor() as cur:
        cur.execute("""SELECT host(i.ip), i.ptr, i.as_domain, i.as_name, i.provider, i.provider_kind,
                              b.org_name, b.netname, b.descr
                       FROM ip_info i LEFT JOIN ip_blocks b ON b.handle = i.block_handle""")
        changes = []
        for ip, ptr, dom, name, old_p, old_k, b_org, b_net, b_descr in cur.fetchall():
            p, k = provider_for(ptr, dom, name, b_org, b_net, b_descr)
            if (p, k) != (old_p, old_k):
                changes.append((p, k, ip))
        cur.executemany("UPDATE ip_info SET provider = %s, provider_kind = %s WHERE ip = %s::inet", changes)
    conn.commit()
    return len(changes)
