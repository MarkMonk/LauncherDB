"""Server turnover per hosting company: new, gone, resold and moved servers. Owner only.

Worked out once a day from our own daily history, for whole UTC days, and logged after regular
checks as LAUNCHERDB_HOSTS. All of it is seen from outside, so these are estimates of what hosts
sell, not their figures: trials, unlisted servers and prices don't show.

  new      an address (IP and query port) first seen that day, unless it is a server that moved
           there (moves.py, strong matches only). ARK rentals with a password count as neither new nor
           gone: they are only listed while they have players
  gone     last seen that day, not answering since either (uptime.py), and not moved away.
           Counted after GONE_SEEN days, final after GONE_FINAL
  resold   the address has a new tenant: a name sharing no distinctive word with the one before (nor nearly), and
           at least MIN_EVIDENCE of: other map, slots or perspective, other mods, other
           description / website / language / world / tags, a gap of 2+ days, or a host's default
           name in between (what a fresh install shows)
  renamed  a name sharing nothing with the old one but too little else changed to tell a new tenant
           from an owner starting over
  moved    strong moves: in and out between hosts, or within one

Each address has its current tenant in server_tenants; resold and renamed go to server_handovers
with the evidence, so the rule can be checked. A name the server already used before (rotating
names) is no handover. host_daily keeps the counts per day and host; the last RECOUNT days are
redone every day because servers come back and moves are matched later.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import statistics
import time
from collections import Counter, defaultdict
from difflib import SequenceMatcher

from . import analysis, config, db
from .mod_report import STOPWORDS

log = logging.getLogger(__name__)

VERSION = "2"               # a new version works everything out again from the daily history
MIN_EVIDENCE = 2
GONE_SEEN, GONE_FINAL = 3, 14
RECOUNT = 20
MOVE_SCORE = 80 if config.IS_ASA else 70     # ARK's strong matches were wrong 7% of the time
OTHER = "(not identified)"
_SETTINGS = ["description", "website", "language", "region", "world", "worldSize", "cluster", "tags",
             "server_class", "playstyle"]
# words in hosts' default names, on top of the general ones
_DEFAULTS = STOPWORDS | set("""
rust scum ark asa zomboid project survival ascended days die 7dtd sdtd my your our gameserver gameservers game
default test testing temp unnamed name setup hosthavoc havoc gtxgaming gtx gaming gportal portal pingperfect
shockbyte zap survivalservers streamline citadel bisect fragnet logicservers xrealm indifferent broccoli
www com net gg org http https the island center ragnarok scorched earth theisland procedural map barren
main public private dedicated linux windows english german russian
""".split())
_WORD = re.compile(r"[^\W\d_]{3,}")


def words(name: str | None) -> frozenset[str]:
    """Distinctive words of a server name; empty for a host's default name."""
    return frozenset(w for w in _WORD.findall(analysis.normalize_name(name)) if w not in _DEFAULTS)


def same_tenant(a: str | None, b: str | None) -> bool:
    """A distinctive word in common, exactly or nearly: 'ScumChanSkiy' / 'SkumChanSkiy',
    'Steathy' / 'ScorchedSteathy'."""
    x, y = words(a), words(b)
    if x & y:
        return True
    for v in x:
        for w in y:
            if min(len(v), len(w)) >= 5 and (v in w or w in v or SequenceMatcher(None, v, w).ratio() >= 0.8):
                return True
    return False


def evidence(old: dict, new: dict, gap_days: int, reset: bool, settings: bool) -> list[str]:
    """What else changed with the name. old / new: map, slots, perspective, mods (None = not read)."""
    out = []
    for k in ("map", "slots", "perspective"):
        if old[k] and new[k] and str(old[k]).lower() != str(new[k]).lower():
            out.append(k)
    a, b = old["mods"], new["mods"]
    if a is not None and b is not None and max(len(a), len(b)) >= 3:
        a, b = set(a), set(b)
        if len(a & b) < 0.2 * len(a | b):
            out.append("mods")
    if settings:
        out.append("settings")
    if gap_days >= 2:
        out.append("gap")
    if reset:
        out.append("default_name")
    return out


def tenants(conn, day: dt.date) -> dict:
    """Compare one day's servers with their tenants and note handovers. Days go in order."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT n.server_id, n.name, coalesce(n.map_name, n.map), n.max_players, n.perspective, l.mod_ids
            FROM server_snapshots n JOIN servers s ON s.id = n.server_id
            LEFT JOIN server_mod_lists l ON l.server_id = n.server_id AND %s BETWEEN l.from_date AND l.to_date
            WHERE n.date = %s AND s.excluded IS NULL AND s.main_server_id IS NULL AND n.name IS NOT NULL""", (day, day))
        today = cur.fetchall()
        cur.execute("SELECT server_id, last_day, name, map, slots, perspective, mods, reset FROM server_tenants")
        known = {r[0]: r[1:] for r in cur.fetchall()}
        cur.execute("""SELECT DISTINCT server_id FROM server_changes
                       WHERE changed_at >= %s::date AND changed_at < %s::date + 1 AND field = ANY(%s)""",
                    (day, day, _SETTINGS))
        settings = {r[0] for r in cur.fetchall()}
        keep, resets, cand = [], [], []
        for sid, name, map_, slots, persp, mods in today:
            w, t = words(name), known.get(sid)
            if not w:
                if t:
                    resets.append(sid)
                continue
            now = {"map": map_, "slots": slots, "perspective": persp, "mods": mods}
            if t is None:
                keep.append((sid, day, day, name, now))
                continue
            if same_tenant(name, t[1]):   # same tenant: what couldn't be read today stays as it was
                old = dict(zip(("map", "slots", "perspective", "mods"), t[2:6]))
                keep.append((sid, None, day, name, {k: v if v is not None else old[k] for k, v in now.items()}))
                continue
            cand.append((sid, name, now, t))
        cur.execute("""SELECT server_id, name FROM server_names WHERE server_id = ANY(%s) AND first_seen < %s::date - 1""",
                    ([c[0] for c in cand], day))
        earlier = defaultdict(set)
        for sid, n in cur.fetchall():
            earlier[sid].add(analysis.normalize_name(n))
        rows, counts = [], Counter()
        for sid, name, now, t in cand:
            if analysis.normalize_name(name) in earlier[sid]:
                counts["rotating"] += 1      # tenant stays; a real return of an old name changes nothing either
                continue
            old = dict(zip(("map", "slots", "perspective", "mods"), t[2:6]))
            gap = (day - t[0]).days
            why = evidence(old, now, gap, t[6], sid in settings)
            kind = "resold" if len(why) >= MIN_EVIDENCE else "renamed"
            counts[kind] += 1
            rows.append((sid, day, kind, t[1], name, why, gap))
            keep.append((sid, day, day, name, now))
        cur.executemany("""
            INSERT INTO server_tenants (server_id, since, last_day, name, map, slots, perspective, mods, reset)
            VALUES (%s, coalesce(%s, %s), %s, %s, %s, %s, %s, %s, false)
            ON CONFLICT (server_id) DO UPDATE SET since = coalesce(%s, server_tenants.since), last_day = EXCLUDED.last_day,
                name = EXCLUDED.name, map = EXCLUDED.map, slots = EXCLUDED.slots, perspective = EXCLUDED.perspective,
                mods = EXCLUDED.mods, reset = false""",
                        [(s, since, day, last, n, x["map"], x["slots"], x["perspective"], x["mods"], since)
                         for s, since, last, n, x in keep])
        # still there, so no gap: a default name in between is one sign, not two
        cur.execute("UPDATE server_tenants SET reset = true, last_day = %s WHERE server_id = ANY(%s)", (day, resets))
        cur.executemany("""INSERT INTO server_handovers (server_id, date, kind, old_name, new_name, evidence, gap_days)
                           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""", rows)
    db.meta_set(conn, "hosts_tenants_day", day.isoformat())   # commits the day with it
    return dict(counts)


_COUNT_SQL = """
WITH s AS (
    SELECT s.id, s.first_seen::date AS first_day, s.last_seen::date AS last_day,
           coalesce(i.provider, %(other)s) AS host, coalesce(i.provider_kind, 'other') AS kind,
           -- ARK rentals with a password are only on our list while they have players (asa.keep)
           %(asa)s AND s.is_official IS NOT TRUE AND EXISTS (
               SELECT 1 FROM server_state st WHERE st.server_id = s.id AND st.state->>'password' = 'true') AS comes_and_goes
    FROM servers s LEFT JOIN ip_info i ON i.ip = s.ip
    WHERE s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'
      AND coalesce(s.trust_score, 100) >= 50
),
mv AS (
    SELECT m.old_id, m.new_id, m.new_first_seen::date AS day FROM server_moves m
    WHERE m.score >= %(score)s AND m.old_returned IS NULL
),
e AS (
    SELECT n.date AS day, s.host, s.kind, 'servers' AS what FROM server_snapshots n JOIN s ON s.id = n.server_id
    WHERE n.date BETWEEN %(a)s AND %(b)s
    UNION ALL
    SELECT n.date, s.host, s.kind, 'with_players' FROM server_snapshots n JOIN s ON s.id = n.server_id
    WHERE n.date BETWEEN %(a)s AND %(b)s AND n.players_peak > 0
    UNION ALL
    SELECT s.first_day, s.host, s.kind, 'new' FROM s
    WHERE s.first_day BETWEEN %(a)s AND %(b)s AND s.first_day > %(start)s::date + 1 AND NOT s.comes_and_goes
      AND NOT EXISTS (SELECT 1 FROM mv WHERE mv.new_id = s.id)
    UNION ALL
    SELECT s.last_day, s.host, s.kind, 'gone' FROM s LEFT JOIN server_uptime u ON u.server_id = s.id
    WHERE s.last_day BETWEEN %(a)s AND LEAST(%(b)s::date, %(today)s::date - %(seen)s)
      AND (u.server_id IS NULL OR u.down_since IS NOT NULL) AND NOT s.comes_and_goes
      AND NOT EXISTS (SELECT 1 FROM mv WHERE mv.old_id = s.id)
    UNION ALL
    SELECT h.date, s.host, s.kind, h.kind FROM server_handovers h JOIN s ON s.id = h.server_id
    WHERE h.date BETWEEN %(a)s AND %(b)s
    UNION ALL
    SELECT mv.day, x.host, x.kind, CASE WHEN x.host = y.host THEN 'moved_within' ELSE x.what END
    FROM mv CROSS JOIN LATERAL (VALUES (mv.new_id, mv.old_id, 'moved_in'), (mv.old_id, mv.new_id, 'moved_out')) v(me, them, what)
    JOIN LATERAL (SELECT s.host, s.kind, v.what FROM s WHERE s.id = v.me) x ON true
    JOIN s y ON y.id = v.them
    WHERE mv.day BETWEEN %(a)s AND %(b)s AND NOT (x.host = y.host AND v.what = 'moved_out')
)
INSERT INTO host_daily (date, host, kind, servers, with_players, new, gone, resold, renamed, moved_in, moved_out, moved_within)
SELECT day, host, max(kind), count(*) FILTER (WHERE what = 'servers'), count(*) FILTER (WHERE what = 'with_players'),
       count(*) FILTER (WHERE what = 'new'),
       CASE WHEN day <= %(today)s::date - %(seen)s THEN count(*) FILTER (WHERE what = 'gone') END,
       count(*) FILTER (WHERE what = 'resold'), count(*) FILTER (WHERE what = 'renamed'),
       count(*) FILTER (WHERE what = 'moved_in'), count(*) FILTER (WHERE what = 'moved_out'),
       count(*) FILTER (WHERE what = 'moved_within')
FROM e GROUP BY day, host
"""


def count(conn, today: dt.date) -> None:
    """Redo host_daily for the last RECOUNT days."""
    with conn.cursor() as cur:
        cur.execute("SELECT min(date) FROM server_snapshots")
        start = cur.fetchone()[0]
        a, b = max(start, today - dt.timedelta(days=RECOUNT)), today - dt.timedelta(days=1)
        cur.execute("DELETE FROM host_daily WHERE date BETWEEN %s AND %s", (a, b))
        cur.execute(_COUNT_SQL, {"a": a, "b": b, "today": today, "start": start, "seen": GONE_SEEN,
                                 "score": MOVE_SCORE, "other": OTHER, "asa": config.IS_ASA})
    conn.commit()


_COLS = ("new", "gone", "resold", "renamed", "moved_in", "moved_out", "moved_within")


def report(conn, today: dt.date, top: int = 14) -> dict:
    """The latest 7 days for which gone servers are counted, per host (biggest first)."""
    b = today - dt.timedelta(days=GONE_SEEN)
    with conn.cursor() as cur:
        cur.execute("SELECT min(date) FROM host_daily WHERE date > %s::date - 7", (b,))
        a = cur.fetchone()[0]
        if a is None or a > b:
            return {"days": None}
        cur.execute(f"""SELECT host, max(kind), round(avg(servers))::int, round(avg(with_players))::int,
                               {', '.join(f'coalesce(sum({c}), 0)::int' for c in _COLS)}
                        FROM host_daily WHERE date BETWEEN %s AND %s GROUP BY host ORDER BY 3 DESC, 1""", (a, b))
        rows = cur.fetchall()
        cur.execute("""SELECT coalesce(i.provider, %s), coalesce(j.provider, %s), count(*) FROM server_moves m
                       JOIN servers o ON o.id = m.old_id JOIN servers n ON n.id = m.new_id
                       LEFT JOIN ip_info i ON i.ip = o.ip LEFT JOIN ip_info j ON j.ip = n.ip
                       WHERE m.score >= %s AND m.old_returned IS NULL AND m.new_first_seen::date BETWEEN %s AND %s
                         AND i.provider IS DISTINCT FROM j.provider
                       GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 6""", (OTHER, OTHER, MOVE_SCORE, a, b))
        flows = [list(r) for r in cur.fetchall()]
        cur.execute("""SELECT h.kind, h.old_name, h.new_name, h.evidence, h.gap_days, coalesce(i.provider, %s)
                       FROM server_handovers h JOIN servers s ON s.id = h.server_id LEFT JOIN ip_info i ON i.ip = s.ip
                       WHERE h.date >= %s ORDER BY h.date DESC, h.server_id""", (OTHER, a))
        hand = cur.fetchall()
    resold = [h for h in hand if h[0] == "resold"]
    return {
        "days": [a.isoformat(), b.isoformat()], "columns": ["host", "kind", "servers", "with_players", *_COLS],
        "total": ["all", "", *(sum(r[k] for r in rows) for k in range(2, 4 + len(_COLS)))],
        "hosts": [list(r) for r in rows[:top]], "hosts_seen": len(rows), "switched": flows,
        "resold_evidence": dict(Counter(w for h in resold for w in h[3]).most_common()),
        "resold_gap_days_median": statistics.median(h[4] for h in resold) if resold else None,
        "examples": [[h[5], h[1][:45], h[2][:45], "+".join(h[3])] for h in resold[:6]],
        "renamed_examples": [[h[5], h[1][:45], h[2][:45], "+".join(h[3])] for h in hand if h[0] == "renamed"][:4],
    }


def run_and_log(conn, now: dt.datetime) -> dict | None:
    """After every regular check; the work is done at the day's first. Never fails the check."""
    try:
        text = db.meta_get(conn, "hosts_report")
        rep = json.loads(text) if text else None
        today = now.date()
        if not rep or rep["version"] != VERSION or rep["computed"] != today.isoformat():
            t0 = time.monotonic()
            done = db.meta_get(conn, "hosts_tenants_day")
            if rep and rep["version"] != VERSION:   # the rule changed: start again
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM server_handovers")
                    cur.execute("DELETE FROM server_tenants")
                done = None
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT date FROM server_snapshots WHERE date < %s AND date > %s ORDER BY 1",
                            (today, dt.date.fromisoformat(done) if done else dt.date(2000, 1, 1)))
                days = [r[0] for r in cur.fetchall()]
            for d in days:
                tenants(conn, d)
            count(conn, today)
            rep = {"computed": today.isoformat(), "version": VERSION, **report(conn, today)}
            conn.commit()
            rep["seconds"] = round(time.monotonic() - t0, 1)
            db.meta_set(conn, "hosts_report", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        log.info("LAUNCHERDB_HOSTS %s", json.dumps(rep, separators=(",", ":"), ensure_ascii=False))
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Host turnover failed")
        return None
