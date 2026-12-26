"""What Rust servers publish about themselves in their rules (A2S_RULES).

Tested 25 Dec 2026 on 535 servers (probe_rust_rules.py): 97% answered, all with a description, map
size and seed, frame rate, object count and uptime; 9 in 10 gave a website, 4 in 10 a Discord link.

Read for servers with players at every regular check and for all at the daily full scan:
  rust_details      the slow-changing part, rewritten only when it changes
  rust_performance  one row per server per day: frame rate, objects, memory, uptime

Frame rate is the server's own, and owners cap it (30, 60, 120, 240, 256 ...), so 30 on one server and
240 on another says nothing by itself. What counts is a server falling well below its own usual figure:
fps_min against fps_max of the last days. `uptime` moves in steps of 15 minutes. The figures are the
server's word, so the public API leaves performance out (owner only) until we know they hold up.

Since 26 Dec 2026 each player list is also held against the uptime of the same check: nobody can have been
connected for longer than the server has been running, so a list full of such players is made up. Counted
per day in rust_performance.list_*; conn_times.py reports it. Measured only: no player count depends on it.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re

from . import names

log = logging.getLogger(__name__)

MAX_TEXT = 4000
LAG_SHARE = 0.5          # "slowed down": a reading under half the server's own best that day
UPTIME_MARGIN = 1800     # uptime moves in 15-minute steps and is read just after the list
MIN_LIST = 10            # shorter lists aren't compared
_PART = re.compile(r"^description_(\d+)$")
_TAG = re.compile(r"</?[a-z][^<>]{0,60}>", re.I)            # <color=#fff>, <b>, <size=12>
_URL = re.compile(r"^(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?::\d+)?(?:[/?#]\S*)?$", re.I)
# the hosting company's or the game's own site, left in place by the owner
DEFAULT_SITES = {"shockbyte.com", "pterodactyl.io", "playrust.com", "rust.facepunch.com", "facepunch.com"}


def _int(v: str | None, low: int, high: int) -> int | None:
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if low <= n <= high else None


def web(v: str | None) -> str | None:
    """A plain http(s) address, else None. Servers send anything here, so nothing else gets through."""
    v = (v or "").strip()
    m = _URL.match(v)
    if not m or len(v) > 500 or any(c in v for c in "<>\"'\\`"):
        return None
    return v if v.lower().startswith(("http://", "https://")) else f"https://{v}"


def parse(rules: dict[str, str]) -> dict:
    parts = sorted((int(m.group(1)), v) for k, v in rules.items() if (m := _PART.match(k)))
    text = "".join(v for _, v in parts) or rules.get("description", "")
    text = _TAG.sub("", text.replace("\\n", "\n").replace("\\t", " ").replace("\x00", "")).strip()[:MAX_TEXT]
    site = web(rules.get("url"))
    host = _URL.match(site).group(1).lower().removeprefix("www.") if site else None
    link = names.discord(rules.get("url") or "") or names.discord(text)
    pve = (rules.get("pve") or "").strip().lower()
    return {
        "description": text or None,
        "website": None if host in DEFAULT_SITES or (site and names.discord(site)) else site,
        "discord": link,
        "header_image": web(rules.get("headerimage")),
        "logo_image": web(rules.get("logoimage")),
        "map_url": next((u for k in ("world.levelurl", "level_url") if (u := web(rules.get(k)))), None),
        "world_size": _int(rules.get("world.size"), 500, 10000),
        "world_seed": _int(rules.get("world.seed"), 0, 2**32),
        "wipe_id": (rules.get("character.wipeid") or "")[:64] or None,
        "mode_name": (rules.get("gmt") or "").strip()[:80] or None,
        "pve": True if pve == "true" else False if pve == "false" else None,
        "fps": _int(rules.get("fps"), 0, 2000),
        "entities": _int(rules.get("ent_cnt"), 0, 10_000_000),
        "memory_mb": _int(rules.get("gc_mb"), 0, 1_000_000),
        "uptime_s": _int(rules.get("uptime"), 0, 10**8),
    }


def over_uptime(plist, uptime_s: int | None) -> tuple[int, int] | None:
    """(players compared, players connected for longer than the server has been up); None: can't tell."""
    if plist is None or uptime_s is None or len(plist.times) < MIN_LIST:
        return None
    return len(plist.times), sum(t > uptime_s + UPTIME_MARGIN for t in plist.times)


DETAILS = ("description", "website", "discord", "header_image", "logo_image", "map_url", "world_size",
           "world_seed", "wipe_id", "mode_name", "pve")


def store(conn, results, now: dt.datetime) -> dict | None:
    """After a regular check is stored. Never fails the check."""
    try:
        read = [(r.server_id, r.details) for r in results if r.server_id and r.details]
        over = {}      # server -> (1 check, players compared, over the uptime, 1 if that's at least half)
        for r in results:
            if r.server_id and r.details and (o := over_uptime(r.plist, r.details["uptime_s"])):
                over[r.server_id] = (1, *o, int(o[1] * 2 >= o[0]))
        cols = ", ".join(DETAILS)
        with conn.cursor() as cur:
            cur.executemany(
                f"""INSERT INTO rust_details (server_id, changed_at, {cols})
                    VALUES (%s, %s, {", ".join(["%s"] * len(DETAILS))})
                    ON CONFLICT (server_id) DO UPDATE SET changed_at = EXCLUDED.changed_at,
                        {", ".join(f"{c} = EXCLUDED.{c}" for c in DETAILS)}
                    WHERE ({", ".join(f"rust_details.{c}" for c in DETAILS)})
                          IS DISTINCT FROM ({", ".join(f"EXCLUDED.{c}" for c in DETAILS)})""",
                [(sid, now, *(d[c] for c in DETAILS)) for sid, d in read])
            changed = max(cur.rowcount, 0)
            cur.executemany(
                """INSERT INTO rust_performance (server_id, date, checks, fps_min, fps_max, fps_sum, entities_max,
                                                 memory_max_mb, uptime_s, last_at,
                                                 list_checks, list_players, list_over, list_over_checks)
                   VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (server_id, date) DO UPDATE SET checks = rust_performance.checks + 1,
                     fps_min = LEAST(rust_performance.fps_min, EXCLUDED.fps_min),
                     fps_max = GREATEST(rust_performance.fps_max, EXCLUDED.fps_max),
                     fps_sum = rust_performance.fps_sum + EXCLUDED.fps_sum,
                     entities_max = GREATEST(rust_performance.entities_max, EXCLUDED.entities_max),
                     memory_max_mb = GREATEST(rust_performance.memory_max_mb, EXCLUDED.memory_max_mb),
                     uptime_s = EXCLUDED.uptime_s, last_at = EXCLUDED.last_at,
                     list_checks = rust_performance.list_checks + EXCLUDED.list_checks,
                     list_players = rust_performance.list_players + EXCLUDED.list_players,
                     list_over = rust_performance.list_over + EXCLUDED.list_over,
                     list_over_checks = rust_performance.list_over_checks + EXCLUDED.list_over_checks""",
                [(sid, now.date(), d["fps"], d["fps"], d["fps"], d["entities"], d["memory_mb"], d["uptime_s"], now,
                  *over.get(sid, (0, 0, 0, 0)))
                 for sid, d in read if d["fps"] is not None])
            rep = {"read": len(read), "changed": changed, **summary(cur, now.date())}
        conn.commit()
        log.info("LAUNCHERDB_RUSTDETAILS %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Storing Rust server details failed")
        return None


def summary(cur, day: dt.date) -> dict:
    cur.execute("""SELECT count(*), count(description), count(website), count(discord), count(map_url), count(world_seed)
                   FROM rust_details""")
    out = dict(zip(("servers", "description", "website", "discord", "map_url", "seed"), cur.fetchone()))
    cur.execute("""SELECT count(*), count(*) FILTER (WHERE checks >= 3),
                          count(*) FILTER (WHERE checks >= 3 AND fps_min < %s * fps_max)
                   FROM rust_performance WHERE date = %s""", (LAG_SHARE, day))
    out["today"] = dict(zip(("servers", "with_3_checks", "slowed_down"), cur.fetchone()))
    # one link on many servers: a big network, or a host's own Discord left in a default text
    cur.execute("""SELECT discord, count(*) FROM rust_details WHERE discord IS NOT NULL
                   GROUP BY discord ORDER BY 2 DESC, 1 LIMIT 8""")
    out["top_discords"] = [list(r) for r in cur.fetchall()]
    return out
