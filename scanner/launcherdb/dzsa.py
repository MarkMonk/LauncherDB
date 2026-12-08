"""Fallback mod lists from the DZSA launcher's public query endpoint."""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)

URL = "https://dayzsalauncher.com/api/v1/query/{ip}/{port}"


async def get_mods(client: httpx.AsyncClient, ip: str, query_port: int) -> list[tuple[int, str]] | None:
    """Return [(workshop_id, name), ...] in load order, or None if unavailable."""
    try:
        r = await client.get(URL.format(ip=ip, port=query_port), timeout=15)
        if r.status_code != 200:
            return None
        data = r.json()
        result = data.get("result") or {}
        mods = result.get("mods")
        if not isinstance(mods, list):
            return None
        out = []
        for m in mods:
            wid = m.get("steamWorkshopId")
            try:
                wid = int(wid)
            except (TypeError, ValueError):
                continue
            if wid > 0:
                out.append((wid, m.get("name") or ""))
        return out
    except Exception as e:  # noqa: BLE001
        log.debug("DZSA lookup failed for %s:%s: %s", ip, query_port, e)
        return None
