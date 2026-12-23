"""Which servers with players the launcher feed leaves out, and why.

GameHub compared our Rust and 7 Days to Die feeds with its own Steam list (22 Dec 2026) and found
servers with up to 300 players missing. After every regular check this logs LAUNCHERDB_LEFT_OUT:
for each reason, how many servers Steam lists with players that aren't in the feed, their players
by Steam's count, and the biggest ones. Reasons, first match wins:

  excluded:<why>   servers.excluded (fake network, name script, ...)
  marked fake      by hand
  duplicate        another listing of the same server (main_server_id; its address is given)
  low trust        under FEED_MIN_TRUST
  no answer        listed by Steam, but it didn't answer our query at this check (with players it is
                   in the feed since 23 Dec 2026, so this should stay empty)
"""
from __future__ import annotations

import json
import logging

from . import gamehub

log = logging.getLogger(__name__)

_SQL = """
WITH t AS (SELECT max(checked_at) AS t FROM player_checks)
SELECT host(s.ip) || ':' || coalesce(s.game_port, s.query_port), left(s.current_name, 40), p.steam_players, p.a2s_players,
       CASE WHEN s.excluded IS NOT NULL THEN 'excluded:' || s.excluded
            WHEN s.override = 'fake' THEN 'marked fake'
            WHEN s.main_server_id IS NOT NULL THEN 'duplicate'
            WHEN s.trust_score < %(min_trust)s THEN 'low trust'
            WHEN NOT p.online THEN 'no answer' ELSE 'other' END AS reason,
       s.trust_score, host(m.ip) || ':' || coalesce(m.game_port, m.query_port), left(m.current_name, 40), mp.steam_players,
       (SELECT string_agg(r->>'code', '+') FROM jsonb_array_elements(coalesce(s.trust_reasons, '[]')) r
        WHERE (r->>'points')::int > 0),
       (SELECT max(x.checked_at) FROM player_checks x WHERE x.server_id = s.id AND x.online)
FROM player_checks p JOIN servers s ON s.id = p.server_id
LEFT JOIN servers m ON m.id = s.main_server_id
LEFT JOIN player_checks mp ON mp.server_id = m.id AND mp.checked_at = p.checked_at
LEFT JOIN server_current c ON c.server_id = s.id AND (c.online OR c.players > 0)
                          AND (c.trust_score IS NULL OR c.trust_score >= %(min_trust)s)
WHERE p.checked_at = (SELECT t FROM t) AND p.steam_players > 0 AND c.server_id IS NULL
ORDER BY p.steam_players DESC
"""


def report(cur, top: int = 10) -> dict:
    cur.execute(_SQL, {"min_trust": gamehub.FEED_MIN_TRUST})
    out: dict[str, dict] = {}
    for addr, name, st, own, reason, trust, main, main_name, main_players, codes, answered in cur.fetchall():
        r = out.setdefault(reason, {"servers": 0, "steam_players": 0, "with_10plus": 0, "top": []})
        r["servers"] += 1
        r["steam_players"] += st
        r["with_10plus"] += st >= 10
        if len(r["top"]) < top:
            r["top"].append([addr, name, st, own] + (
                [main, main_name, main_players] if reason == "duplicate" else [trust, codes] if reason == "low trust"
                else [answered.isoformat(timespec="minutes") if answered else None] if reason == "no answer" else []))
    return out


def run_and_log(conn) -> dict:
    with conn.cursor() as cur:
        rep = report(cur)
    conn.commit()
    log.info("LAUNCHERDB_LEFT_OUT %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
    return rep
