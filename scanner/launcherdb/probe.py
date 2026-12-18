"""One-off look at a game we don't cover yet, to decide whether to add it (Dec 2026: Project Zomboid,
then Conan Exiles).

Run once by the DayZ scanner a few minutes after start-up (main.serve), then never again for
the same app (meta 'probe_<appid>_done'). It reads Steam's server list for the app, queries a
sample of the servers (A2S_INFO and A2S_RULES), and logs one summary line,
LAUNCHERDB_PROBE_<NAME>: how many servers and players Steam lists, how many answer, the
versions, maps and tags they report, which rules they publish (with short example values),
and whether any rule looks like a Workshop mod list. Nothing is stored except the summary in
meta. The sample is small and paced, so it doesn't disturb the regular scans.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections import Counter

import httpx

from . import a2s, db, steam

log = logging.getLogger(__name__)

SAMPLE_WITH_PLAYERS = 200
SAMPLE_EMPTY = 100
CONCURRENCY = 30
TIMEOUT = 2.5
_IDS = re.compile(r"^\d{6,12}(\s*[;,]\s*\d{6,12})*;?$")


def _top(counter: Counter, n: int = 12) -> list:
    return [[k, v] for k, v in counter.most_common(n)]


def _short(v: str, n: int = 80) -> str:
    return v if len(v) <= n else v[:n] + f"…(+{len(v) - n})"


async def _list(client: httpx.AsyncClient, app_id: int, capped: list | None = None) -> list[steam.ListedServer]:
    base = f"\\appid\\{app_id}"
    seen: dict[tuple[str, int], steam.ListedServer] = {}
    for f in (base, base + "\\noplayers\\1", base + "\\nor\\1\\noplayers\\1"):
        rows = await steam._get_list(client, f)          # noqa: SLF001 (same package)
        if capped is not None and steam._capped(len(rows)):   # noqa: SLF001
            capped.append([f, len(rows)])
        for row in rows:
            s = steam._parse_server(row)                 # noqa: SLF001
            if s:
                seen[(s.ip, s.query_port)] = s
    return list(seen.values())


async def _ask(s: steam.ListedServer, sem: asyncio.Semaphore) -> tuple[steam.ListedServer, object, object]:
    async with sem:
        try:
            info = await a2s.query_info(s.ip, s.query_port, TIMEOUT)
        except Exception as e:  # noqa: BLE001
            return s, None, type(e).__name__
        try:
            rules = await a2s.query_rules(s.ip, s.query_port, TIMEOUT)
        except Exception as e:  # noqa: BLE001
            rules = type(e).__name__
        return s, info, rules


def summarise(listed: list[steam.ListedServer], answers: list[tuple]) -> dict:
    with_players = [s for s in listed if s.players > 0]
    out: dict = {
        "steam_list": {
            "servers": len(listed), "ips": len({s.ip for s in listed}),
            "with_players": len(with_players), "players": sum(s.players for s in listed),
            "players_top_server": max((s.players for s in listed), default=0),
            "players_buckets": dict(Counter(
                "0" if s.players == 0 else "1-4" if s.players < 5 else "5-19" if s.players < 20
                else "20-49" if s.players < 50 else "50+" for s in listed)),
            "max_players_top": _top(Counter(s.max_players for s in listed), 8),
            "versions_top": _top(Counter(s.version for s in listed), 10),
            "maps_top": _top(Counter(s.map for s in listed), 10),
            "tags_top": _top(Counter(t for s in listed for t in (s.gametype or "").split(",") if t), 20),
            "biggest_ips": _top(Counter(s.ip for s in listed), 5),
            "ips_with_10plus": sum(1 for n in Counter(s.ip for s in listed).values() if n >= 10),
            "named_official": sum(1 for s in listed if re.search(r"\bofficial\b", s.name or "", re.I)),
            "named_official_players": sum(s.players for s in listed
                                          if re.search(r"\bofficial\b", s.name or "", re.I)),
        },
    }
    infos = [(s, i, r) for s, i, r in answers if i is not None]
    rule_keys: Counter = Counter()
    examples: dict[str, str] = {}
    mod_like: Counter = Counter()
    rules_ok = 0
    for _s, _i, rules in infos:
        if not isinstance(rules, list):
            continue
        rules_ok += 1
        for k, v in rules:
            key, val = a2s.decode_text(k), a2s.decode_text(v)
            rule_keys[key] += 1
            examples.setdefault(key, _short(val))
            if "mod" in key.lower() or "workshop" in key.lower() or (len(val) > 20 and _IDS.match(val.strip())):
                mod_like[key] += 1
    out["sample"] = {
        "asked": len(answers), "answered": len(infos),
        "errors": dict(Counter(r for _s, i, r in answers if i is None)),
        "players_a2s_vs_steam": [sum(i.players for _s, i, _r in infos), sum(s.players for s, _i, _r in infos)],
        "versions_top": _top(Counter(i.version for _s, i, _r in infos), 10),
        "keywords_top": _top(Counter(t for _s, i, _r in infos for t in (i.keywords or "").split(",") if t), 25),
        "password": sum(1 for _s, i, _r in infos if i.password),
        "game_port_differs": sum(1 for s, i, _r in infos if i.game_port and i.game_port != s.query_port),
        "rules_answered": rules_ok,
        "rules_errors": dict(Counter(r for _s, i, r in infos if isinstance(r, str))),
        "rule_keys_top": [[k, n, examples[k]] for k, n in rule_keys.most_common(40)],
        "mod_like_rules": _top(mod_like, 10),
        "example_names": [_short(s.name, 60) for s, _i, _r in infos[:8]],
    }
    return out


async def run(conn, app_id: int, name: str) -> dict:
    capped: list = []
    async with httpx.AsyncClient() as client:
        listed = await _list(client, app_id, capped)
    with_players = [s for s in listed if s.players > 0]
    empty = [s for s in listed if s.players == 0]
    rnd = random.Random(app_id)
    sample = (sorted(with_players, key=lambda s: -s.players)[:SAMPLE_WITH_PLAYERS]
              + rnd.sample(empty, min(SAMPLE_EMPTY, len(empty))))
    sem = asyncio.Semaphore(CONCURRENCY)
    answers = await asyncio.gather(*[_ask(s, sem) for s in sample])
    rep = {"app_id": app_id, "game": name, "capped_requests": capped, **summarise(listed, answers)}
    text = json.dumps(rep, separators=(",", ":"), ensure_ascii=False)[:15000]
    db.meta_set(conn, f"probe_{app_id}", text)
    db.meta_set(conn, f"probe_{app_id}_done", "1")
    log.info("LAUNCHERDB_PROBE_%s %s", name.upper().replace(" ", "_"), text)
    return rep


def run_once(app_id: int, name: str) -> None:
    """Scheduler job: probe the app unless it was probed before. Never raises."""
    conn = db.connect()
    try:
        if db.meta_get(conn, f"probe_{app_id}_done"):
            return
        asyncio.run(run(conn, app_id, name))
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Probe of app %s failed", app_id)
    finally:
        conn.close()
