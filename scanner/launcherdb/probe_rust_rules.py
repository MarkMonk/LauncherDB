"""One-off: what do Rust servers publish in their rules (A2S_RULES)? (25 Dec 2026)

Rust servers are said to report their frame rate, object count, uptime, world size and seed, a
description, a website and a header image there; the scanner only asks for the info reply so far.
This asks a sample (the busiest servers, a random set with players, a random set without) twice,
GAP seconds apart, so we can see who answers, which fields are filled in, whether the figures look
real (is uptime moving, how steady is the frame rate) and how many Discord links we would gain.

Run once by the Rust scanner after start-up (meta 'probe_rust_rules_done'). Read only: it logs one
line per part, LAUNCHERDB_PROBE_RUST, and stores nothing else. Rules hold no player names.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import statistics
from collections import Counter
from urllib.parse import urlparse

from . import a2s, db, names, sdtd

log = logging.getLogger(__name__)

META_KEY = "probe_rust_rules_done"
SIZES = {"busiest": 150, "with_players": 200, "empty": 200}
RATE = 15          # servers a second
TRIES = 3
GAP = 180          # seconds between the two rounds
_PART = re.compile(r"^description_(\d+)$")
_TEXT = ("description", "url", "headerimage", "logoimage")    # shown as counts, never as samples


def pick(cur) -> dict[str, list[tuple]]:
    """group -> [(ip, query_port, players, discord)], visible servers that answered the last check."""
    base = """SELECT host(c.ip), c.query_port, coalesce(c.players, 0), c.discord
              FROM server_current c JOIN servers s ON s.id = c.server_id
              WHERE c.online AND s.excluded IS NULL AND s.main_server_id IS NULL"""
    out, seen = {}, set()
    for group, where in (("busiest", " ORDER BY c.players DESC NULLS LAST, c.server_id LIMIT %s"),
                         ("with_players", " AND c.players > 0 ORDER BY md5(c.server_id::text) LIMIT %s"),
                         ("empty", " AND coalesce(c.players, 0) = 0 ORDER BY md5(c.server_id::text) LIMIT %s")):
        cur.execute(base + where, (SIZES[group],))
        rows = [r for r in cur.fetchall() if (r[0], r[1]) not in seen]
        seen.update((r[0], r[1]) for r in rows)
        out[group] = rows
    return out


def text_of(rules: dict[str, str]) -> str:
    """The description, joined from its numbered parts."""
    parts = sorted((int(m.group(1)), v) for k, v in rules.items() if (m := _PART.match(k)))
    return "".join(v for _, v in parts) or rules.get("description", "")


def number(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


async def _round(servers: list[tuple]) -> dict[tuple, dict[str, str] | str]:
    async def one(i, s):
        await asyncio.sleep(i / RATE)
        err = "none"
        for _ in range(TRIES):
            try:
                return s[:2], sdtd.decode(await a2s.query_rules(s[0], s[1], 3.0))
            except Exception as e:  # noqa: BLE001
                err = type(e).__name__
        return s[:2], err
    return dict(await asyncio.gather(*(one(i, s) for i, s in enumerate(servers))))


def _spread(values: list[float]) -> dict | None:
    v = sorted(values)
    if not v:
        return None
    return {"n": len(v), "min": v[0], "p10": v[len(v) // 10], "median": statistics.median(v),
            "p90": v[len(v) * 9 // 10], "max": v[-1]}


def summarise(groups: dict[str, list[tuple]], r1: dict, r2: dict) -> dict:
    out: dict = {"groups": {}}
    keys, samples = Counter(), {}
    good = {k: v for k, v in r1.items() if isinstance(v, dict) and v}
    for group, servers in groups.items():
        mine = [(s, good[s[:2]]) for s in servers if s[:2] in good]
        texts = [(s, r, text_of(r)) for s, r in mine]
        links = [names.discord(t) or names.discord(r.get("url", "")) for _, r, t in texts]
        out["groups"][group] = {
            "asked": len(servers), "answered": len(mine),
            "answered_twice": sum(1 for s, _ in mine if isinstance(r2.get(s[:2]), dict)),
            "errors": dict(Counter(r1[s[:2]] for s in servers if isinstance(r1.get(s[:2]), str))),
            "description": sum(1 for *_, t in texts if t.strip()),
            "website": sum(1 for _, r, _t in texts if r.get("url", "").strip()),
            "header_image": sum(1 for _, r, _t in texts if r.get("headerimage", "").strip()),
            "discord": sum(1 for x in links if x),
            "discord_new": sum(1 for (s, *_), x in zip(texts, links) if x and not s[3]),
            "numbers": {k: _spread([n for _, r in mine if (n := number(r.get(k))) is not None])
                        for k in ("fps", "fps_avg", "ent_cnt", "uptime", "world.size", "gc_mb")},
        }
    for r in good.values():
        for k, v in r.items():
            k = "description_N" if _PART.match(k) else k
            keys[k] += 1
            if not k.startswith(_TEXT) and len(samples.setdefault(k, [])) < 3 and v[:40] not in samples[k]:
                samples[k].append(v[:40])
    out["keys"] = keys.most_common(60)
    out["samples"] = dict(list(samples.items())[:60])
    out["website_hosts"] = Counter(
        h.removeprefix("www.") for r in good.values()
        if (h := (urlparse(r.get("url", "").strip() if "//" in r.get("url", "") else "//" + r.get("url", "").strip())
                  .hostname or ""))).most_common(15)
    both = [(r1[k], r2[k]) for k in good if isinstance(r2.get(k), dict)]
    diffs = {k: [b - a for x, y in both if (a := number(x.get(k))) is not None and (b := number(y.get(k))) is not None]
             for k in ("uptime", "fps", "fps_avg", "ent_cnt")}
    out["change_between_rounds"] = {k: _spread(v) for k, v in diffs.items()}
    # busy servers one by one: address, players, fps, average fps, objects, uptime in hours, map size
    out["busy"] = [[f"{s[0]}:{s[1]}", s[2]] + [good[s[:2]].get(k) for k in ("fps", "fps_avg", "ent_cnt", "uptime", "world.size")]
                   for s in groups.get("busiest", []) if s[:2] in good][:25]
    return out


async def run(conn) -> dict:
    with conn.cursor() as cur:
        groups = pick(cur)
    conn.commit()
    everything = [s for g in groups.values() for s in g]
    r1 = await _round(everything)
    await asyncio.sleep(GAP)
    return summarise(groups, r1, await _round(everything))


def run_once() -> None:
    conn = db.connect()
    try:
        if db.meta_get(conn, META_KEY):
            return
        rep = asyncio.run(run(conn))
        db.meta_set(conn, META_KEY, "1")
        conn.commit()
        for part, value in rep.items():
            log.info("LAUNCHERDB_PROBE_RUST %s %s", part, json.dumps(value, separators=(",", ":"), ensure_ascii=False))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Rust rules probe failed")
    finally:
        conn.close()
