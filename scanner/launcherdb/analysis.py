"""Phase 2: duplicate detection and trust score.

Runs after every full scan and light check, over every server Steam listed in the last
day. Everything is recomputed each time from what is in the database, so thresholds can
be tuned and the scores follow on the next run.

Duplicates
    Two listings are the same server when they share Steam's server ID, or when their
    fingerprint (name, map, max players, mod list, version) matches and they sit on the
    same IP or the same /24 network. Each group keeps one main server (most players, then
    the oldest); the others point to it through `servers.main_server_id`, and
    `server_links` records how they were matched and how sure that is.

Trust score
    Starts at 100; each warning sign takes points off and is listed in
    `servers.trust_reasons` with its code, points and a plain explanation. A manual
    override ('genuine' or 'fake') wins over everything.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from . import config

log = logging.getLogger(__name__)

# Points taken off for each warning sign.
POINTS = {
    "on_farm_ip": 40,                # shares an IP with a server farm
    "on_fake_network": 30,           # on a network flagged for many listings and no real players
    "not_answering": 40,
    "fake_player_list": 45,          # claims more players than Steam, and its player list disproves it
    "list_confirms_players": 0,      # claims more than Steam, but its player list backs the claim
    "inflated_players": 35,          # server's own count higher than Steam's on most checks
    "inflated_players_once": 15,     # ... on some checks
    "steam_count_higher": 10,        # Steam's count higher than the server's own on most checks
    "over_capacity": 30,
    "crowded_ip_high": 35,
    "crowded_ip": 20,
    "outdated_version": 15,
    "low_uptime": 25,
    "patchy_uptime": 10,
    "empty_all_day": 5,
    "new_server": 5,
}


SILENT_MIN_PEAK = 10       # Steam's count, highest of the last 24 hours


@dataclass
class ServerFacts:
    id: int
    ip: str
    query_port: int
    steam_id: str | None
    name: str
    map_name: str | None
    version: str | None
    override: str | None
    first_seen: dt.datetime
    last_answered: dt.datetime | None
    max_players: int | None = None
    steam_players: int | None = None   # latest check
    a2s_players: int | None = None     # latest check
    checks_24h: int = 0
    answered_24h: int = 0
    inflated_24h: int = 0          # checks where the server's own count beat Steam's by the margin
    peak_24h: int | None = None
    checks_7d: int = 0
    answered_7d: int = 0
    days_7d: int = 0
    steam_higher_24h: int = 0
    list_fake_24h: int = 0
    list_confirmed_24h: int = 0
    asn: int | None = None
    mods: list[int] = field(default_factory=list)
    own_sum_24h: int = 0           # both counts added up over the checks that have both
    steam_sum_24h: int = 0


@dataclass
class Link:
    main_id: int
    method: str
    confidence: int
    detail: str


# ---------------------------------------------------------------- fingerprints

_TIME = re.compile(r"\b\d{1,2}:\d{2}\b")
_COUNTS = re.compile(r"\b\d+\s*/\s*\d+\b")                      # "12/60"
_QUEUE = re.compile(r"\bq(?:ueue)?\s*[:\-]?\s*\d+\b", re.I)      # "queue: 5", "Q 3"
_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)


def normalize_name(name: str | None) -> str:
    """Server name without the parts that change from check to check."""
    s = (name or "").lower()
    s = _TIME.sub(" ", s)
    s = _COUNTS.sub(" ", s)
    s = _QUEUE.sub(" ", s)
    return " ".join(_NON_WORD.sub(" ", s).split())


def fingerprint(f: ServerFacts) -> str | None:
    name = normalize_name(f.name)
    if len(name) < 6:
        return None  # too generic to identify a server
    data = "|".join([
        name, (f.map_name or "").lower(), str(f.max_players or 0),
        ",".join(str(m) for m in sorted(f.mods)), f.version or "",
    ])
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def network_of(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


# ---------------------------------------------------------------- duplicates

def _main_key(f: ServerFacts):
    # Best first: marked genuine, most players, answering, oldest, lowest id.
    players = max(f.peak_24h or 0, f.a2s_players or 0)
    return (f.override == "genuine", players, f.answered_24h > 0, -f.first_seen.timestamp(), -f.id)


def find_duplicates(facts: list[ServerFacts], prints: dict[int, str | None]) -> dict[int, Link]:
    """Server id -> link to its main server, for every server that is a duplicate."""
    by_id = {f.id: f for f in facts}
    parent = {f.id: f.id for f in facts}
    best_edge: dict[int, tuple[int, str, str]] = {}  # id -> (confidence, method, detail)

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a, b, conf, method, detail):
        parent[find(a)] = find(b)
        for x in (a, b):
            if x not in best_edge or best_edge[x][0] < conf:
                best_edge[x] = (conf, method, detail)

    def join_all(groups, conf, method, detail_fn):
        for key, ids in groups.items():
            if len(ids) < 2:
                continue
            for other in ids[1:]:
                join(ids[0], other, conf, method, detail_fn(key, len(ids)))

    by_steam: dict[str, list[int]] = defaultdict(list)
    by_print_ip: dict[tuple, list[int]] = defaultdict(list)
    by_print_net: dict[tuple, list[int]] = defaultdict(list)
    for f in facts:
        if f.override == "fake":
            continue
        if f.steam_id:
            by_steam[f.steam_id].append(f.id)
        fp = prints.get(f.id)
        if fp:
            by_print_ip[(fp, f.ip)].append(f.id)
            by_print_net[(fp, network_of(f.ip))].append(f.id)

    join_all(by_steam, 100, "steam_id",
             lambda k, n: f"{n} addresses report the same Steam server ID")
    join_all(by_print_ip, 90, "fingerprint_same_ip",
             lambda k, n: f"{n} listings on {k[1]} with the same name, map, slots, mods and version")
    join_all(by_print_net, 75, "fingerprint_same_network",
             lambda k, n: f"{n} listings on network {k[1]} "
                          "with the same name, map, slots, mods and version")

    groups: dict[int, list[int]] = defaultdict(list)
    for f in facts:
        groups[find(f.id)].append(f.id)

    links: dict[int, Link] = {}
    for ids in groups.values():
        if len(ids) < 2:
            continue
        main = max(ids, key=lambda i: _main_key(by_id[i]))
        for i in ids:
            if i == main:
                continue
            conf, method, detail = best_edge[i]
            links[i] = Link(main, method, conf, detail)
    return links


DISTINCT_MIN_PEAK = 5
DISTINCT_MIN_CHECKS = 3


def distinct(a: dict, b: dict) -> bool:
    """Two servers' player counts per check (last 24 h): do they show two separate servers? One
    server listed twice has the same count in both listings at the same moment."""
    pairs = [(a[t], b[t]) for t in a.keys() & b.keys() if max(a[t], b[t]) >= DISTINCT_MIN_PEAK]
    if len(pairs) < DISTINCT_MIN_CHECKS:
        return False
    return sum(abs(x - y) > max(2, 0.1 * max(x, y)) for x, y in pairs) >= 0.5 * len(pairs)


def drop_distinct(conn, facts: list[ServerFacts], links: dict[int, Link], now: dt.datetime) -> int:
    """Remove fingerprint links between servers that both have players, in different numbers
    (operators run several servers with one name, e.g. NORTHWIND's six on 144.217.180.3)."""
    peak = {f.id: f.peak_24h or 0 for f in facts}
    ask = {i: link.main_id for i, link in links.items() if link.method.startswith("fingerprint")
           and peak[i] >= DISTINCT_MIN_PEAK and peak[link.main_id] >= DISTINCT_MIN_PEAK}
    if not ask:
        return 0
    series: dict[int, dict] = defaultdict(dict)
    with conn.cursor() as cur:
        cur.execute("""SELECT server_id, checked_at,
                              CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                                   ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END
                       FROM player_checks WHERE server_id = ANY(%s) AND checked_at > %s - interval '24 hours'""",
                    (sorted(set(ask) | set(ask.values())), now))
        for sid, at, n in cur.fetchall():
            if n is not None:
                series[sid][at] = n
    out = [i for i, main in ask.items() if distinct(series[i], series[main])]
    for i in out:
        del links[i]
    return len(out)


# ---------------------------------------------------------------- trust score

def _version_key(v: str | None) -> tuple[int, int] | None:
    m = re.match(r"^\s*(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


@dataclass
class Context:
    now: dt.datetime
    ip_counts: Counter
    current_version: tuple[int, int] | None
    data_since: dt.datetime   # first scan in the database
    farm_ips: dict = field(default_factory=dict)   # ip -> listings, for farms seen in the last day
    fake_asns: dict = field(default_factory=dict)  # asn -> name, networks currently flagged


def build_context(facts: list[ServerFacts], now: dt.datetime, data_since: dt.datetime,
                  farm_ips: dict | None = None, fake_asns: dict | None = None) -> Context:
    versions = Counter(v for f in facts if f.answered_24h and (v := _version_key(f.version)))
    current = versions.most_common(1)[0][0] if versions else None
    return Context(now, Counter(f.ip for f in facts), current, data_since, farm_ips or {}, fake_asns or {})


RUST_CLOSE_SHARE = 0.5


def counts_close(f: ServerFacts) -> bool:
    """Rust: over the last day Steam showed at least half of the server's own count. Busy Rust servers
    often run ahead of Steam's figure and raise their slots as they fill (23 Dec 2026: Atlas US 2X,
    209 against 175), so that isn't held against them. WEREWOLF 5x, 233 against 22, isn't close."""
    return config.IS_RUST and f.own_sum_24h > 0 and f.steam_sum_24h >= RUST_CLOSE_SHARE * f.own_sum_24h


def silent_but_busy(f: ServerFacts) -> bool:
    """Never answers our queries, but Steam lists it with players: real servers behind a filter
    (23 Dec 2026: Brits PvE Worlds US with 331 players, the LUNARUST network, OrigemZ)."""
    return f.answered_24h == 0 and (f.steam_players or 0) > 0 and (f.peak_24h or 0) >= SILENT_MIN_PEAK


def score(f: ServerFacts, ctx: Context) -> tuple[int, list[dict]]:
    if f.override == "fake":
        return 0, [{"code": "override", "points": 100, "detail": "Marked fake by hand"}]
    if f.override == "genuine":
        return 100, [{"code": "override", "points": 0, "detail": "Marked genuine by hand"}]

    reasons: list[dict] = []

    def add(code, detail):
        reasons.append({"code": code, "points": POINTS[code], "detail": detail})

    if f.ip in ctx.farm_ips:
        add("on_farm_ip", f"Shares {f.ip} with a server farm of {ctx.farm_ips[f.ip]} mostly empty listings")

    if f.asn is not None and f.asn in ctx.fake_asns:
        add("on_fake_network", f"On network AS{f.asn} ({ctx.fake_asns[f.asn]}), which lists many servers "
                               f"with almost no real players")

    answered_recently = f.last_answered is not None and f.last_answered > ctx.now - dt.timedelta(hours=24)
    if f.answered_24h == 0 and not answered_recently:
        add("not_answering", "Listed by Steam but did not answer a direct query in the last 24 hours")

    answered_checks = max(f.answered_24h, 1)
    latest = (f"latest: server says {f.a2s_players}, Steam lists {f.steam_players}"
              if f.steam_players is not None and f.a2s_players is not None else "")
    if f.list_fake_24h:
        add("fake_player_list", f"Claims more players than Steam lists, and its player list does not "
                                f"back it up ({f.list_fake_24h} of {f.answered_24h} checks; {latest})")
    elif f.inflated_24h and f.list_confirmed_24h:
        add("list_confirms_players", f"Steam lists fewer players, but the server's player list "
                                     f"confirms its own count ({latest})")
    elif f.inflated_24h and not counts_close(f):
        what = (f"The server reported more players than Steam lists on {f.inflated_24h} "
                f"of {f.answered_24h} checks ({latest}); its player list has not been checked yet")
        add("inflated_players" if f.inflated_24h * 2 >= answered_checks else "inflated_players_once", what)
    elif f.steam_higher_24h * 2 >= answered_checks and f.steam_higher_24h:
        add("steam_count_higher", f"Steam listed more players than the server reported on "
                                  f"{f.steam_higher_24h} of {f.answered_24h} checks ({latest})")

    if f.max_players and f.max_players > 0:
        top = max(f.a2s_players or 0, f.steam_players or 0)
        if top > f.max_players and not counts_close(f):
            add("over_capacity", f"{top} players reported on a {f.max_players}-slot server")

    empty = (f.peak_24h or 0) == 0 and (f.steam_players or 0) == 0
    on_ip = ctx.ip_counts[f.ip]
    if empty and on_ip >= config.IP_CROWD_HIGH:
        add("crowded_ip_high", f"Empty, and one of {on_ip} servers listed on {f.ip}")
    elif empty and on_ip >= config.IP_CROWD:
        add("crowded_ip", f"Empty, and one of {on_ip} servers listed on {f.ip}")

    vk = _version_key(f.version)
    if vk and ctx.current_version and vk < ctx.current_version:
        add("outdated_version", f"Runs {f.version}; most servers run "
                                f"{ctx.current_version[0]}.{ctx.current_version[1]}")

    if f.days_7d >= config.TRUST_MIN_HISTORY_DAYS and f.checks_7d:
        ratio = f.answered_7d / f.checks_7d
        if silent_but_busy(f):
            pass    # "not_answering" says it already: some hosts' filters block our queries
        elif ratio < 0.5:
            add("low_uptime", f"Answered {ratio:.0%} of checks over the last {f.days_7d} days")
        elif ratio < 0.8:
            add("patchy_uptime", f"Answered {ratio:.0%} of checks over the last {f.days_7d} days")

    if f.answered_24h >= 3 and (f.peak_24h or 0) == 0:
        add("empty_all_day", f"No players on any of {f.answered_24h} checks in the last 24 hours")

    # Only once the database is older than a week, otherwise every server looks new.
    week = dt.timedelta(days=7)
    if ctx.now - ctx.data_since > week and f.first_seen > ctx.now - week:
        add("new_server", f"First seen {f.first_seen:%Y-%m-%d}")

    total = 100 - sum(r["points"] for r in reasons)
    return max(0, min(100, total)), reasons


# ---------------------------------------------------------------- database

_FACTS_SQL = """
WITH active AS (
    SELECT * FROM servers WHERE game = %(game)s AND excluded IS NULL
      AND last_seen > %(now)s - interval '26 hours'
),
latest AS (
    SELECT DISTINCT ON (server_id) server_id, steam_players, a2s_players, max_players
    FROM player_checks WHERE checked_at > %(now)s - interval '26 hours'
    ORDER BY server_id, checked_at DESC
),
day AS (
    SELECT server_id,
           count(*)                                AS checks,
           count(*) FILTER (WHERE online)          AS answered,
           count(*) FILTER (WHERE online AND a2s_players IS NOT NULL AND steam_players IS NOT NULL
                            AND a2s_players > steam_players
                                + GREATEST(%(margin)s, steam_players * %(ratio)s)) AS inflated,
           count(*) FILTER (WHERE online AND a2s_players IS NOT NULL AND steam_players IS NOT NULL
                            AND steam_players > a2s_players
                                + GREATEST(%(margin)s, a2s_players * %(ratio)s)) AS steam_higher,
           -- honest peak: the server's own count if its player list confirms it, else the lower
           -- of the two counts (either can be faked upwards)
           max(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                    ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players))
               END) AS peak,
           sum(a2s_players)   FILTER (WHERE online AND a2s_players IS NOT NULL AND steam_players IS NOT NULL) AS own_sum,
           sum(steam_players) FILTER (WHERE online AND a2s_players IS NOT NULL AND steam_players IS NOT NULL) AS steam_sum,
           count(*) FILTER (WHERE list_verdict = 'fake')      AS list_fake,
           count(*) FILTER (WHERE list_verdict = 'confirmed') AS list_confirmed,
           count(*) FILTER (WHERE list_verdict = 'inflated')  AS list_inflated
    FROM player_checks WHERE checked_at > %(now)s - interval '24 hours'
    GROUP BY server_id
),
week AS (
    SELECT server_id, sum(checks) AS checks, sum(answered_checks) AS answered, count(*) AS days
    FROM server_snapshots WHERE date > (%(now)s::date - 7)
    GROUP BY server_id
),
mods AS (
    SELECT DISTINCT ON (server_id) server_id, ARRAY(SELECT unnest(mod_ids) ORDER BY 1) AS mods
    FROM server_mod_lists WHERE to_date > (%(now)s::date - 3) AND mod_ids <> '{}'
    ORDER BY server_id, to_date DESC
)
SELECT a.id, host(a.ip), a.query_port, a.steam_id, coalesce(a.current_name, ''), a.map_name,
       a.version, a.override, a.first_seen, a.last_answered,
       l.max_players, l.steam_players, l.a2s_players,
       coalesce(d.checks, 0), coalesce(d.answered, 0), coalesce(d.inflated, 0), d.peak,
       coalesce(w.checks, 0), coalesce(w.answered, 0), coalesce(w.days, 0),
       coalesce(m.mods, '{}'), coalesce(d.steam_higher, 0),
       coalesce(d.list_fake, 0),
       -- idle players (Rust): counted at Steam's figure, but the list does back the claim, so no trust is lost
       coalesce(d.list_confirmed, 0) + CASE WHEN a.inflated_why = 'idle' THEN
                                            coalesce(d.list_inflated, 0) ELSE 0 END, ii.asn,
       coalesce(d.own_sum, 0), coalesce(d.steam_sum, 0)
FROM active a
LEFT JOIN ip_info ii ON ii.ip = a.ip
LEFT JOIN latest l ON l.server_id = a.id
LEFT JOIN day d    ON d.server_id = a.id
LEFT JOIN week w   ON w.server_id = a.id
LEFT JOIN mods m   ON m.server_id = a.id
"""


def load_facts(conn, now: dt.datetime) -> list[ServerFacts]:
    with conn.cursor() as cur:
        cur.execute(_FACTS_SQL, {"now": now, "game": config.GAME, "margin": config.INFLATION_MARGIN,
                                 "ratio": config.INFLATION_RATIO})
        return [ServerFacts(*row[:17], checks_7d=int(row[17]), answered_7d=int(row[18]),
                            days_7d=int(row[19]), mods=list(row[20]), steam_higher_24h=int(row[21]),
                            list_fake_24h=int(row[22]), list_confirmed_24h=int(row[23]),
                            asn=row[24], own_sum_24h=int(row[25]), steam_sum_24h=int(row[26]))
                for row in cur.fetchall()]


def _farm_ips(conn, now: dt.datetime) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT host(ip), listings FROM farms WHERE last_seen > %s - interval '26 hours'", (now,))
        return dict(cur.fetchall())


def _fake_asns(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT asn, as_name FROM fake_networks WHERE flagged")
        return dict(cur.fetchall())


def _data_since(conn) -> dt.datetime | None:
    with conn.cursor() as cur:
        cur.execute("SELECT min(started_at) FROM scan_runs")
        return cur.fetchone()[0]


def run(conn, now: dt.datetime | None = None) -> dict:
    """Recompute duplicates and trust scores. Returns a short summary."""
    now = now or dt.datetime.now(dt.timezone.utc)
    facts = load_facts(conn, now)
    if not facts:
        return {"servers": 0}
    prints = {f.id: fingerprint(f) for f in facts}
    links = find_duplicates(facts, prints)
    split = drop_distinct(conn, facts, links, now)
    if split:
        log.info("Same name, map, slots, mods and version but different player counts, so not duplicates: %d", split)
    ctx = build_context(facts, now, _data_since(conn) or now, _farm_ips(conn, now), _fake_asns(conn))

    rows = []
    buckets = Counter()
    for f in facts:
        s, reasons = score(f, ctx)
        link = links.get(f.id)
        rows.append((s, Jsonb(reasons), link.main_id if link else None, prints[f.id], now, f.id))
        buckets["80+" if s >= 80 else "50-79" if s >= 50 else "20-49" if s >= 20 else "0-19"] += 1

    with conn.cursor() as cur:
        cur.executemany(
            """UPDATE servers SET trust_score = %s, trust_reasons = %s, main_server_id = %s,
                                  fingerprint = %s, trust_updated_at = %s
               WHERE id = %s""",
            rows,
        )
        cur.executemany(
            """UPDATE server_snapshots SET trust_score = %s
               WHERE server_id = %s AND date = %s::date""",
            [(r[0], r[5], now) for r in rows],
        )
        # server_links holds current links only: drop every link not found in this run
        # (including servers that were excluded or stopped being listed).
        cur.execute("DELETE FROM server_links WHERE NOT (server_id = ANY(%s))", (list(links),))
        cur.execute("UPDATE servers SET main_server_id = NULL "
                    "WHERE main_server_id IS NOT NULL AND NOT (id = ANY(%s))", (list(links),))
        cur.executemany(
            """INSERT INTO server_links (server_id, main_server_id, method, confidence, detail,
                                         first_detected, last_detected)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (server_id) DO UPDATE SET
                   main_server_id = EXCLUDED.main_server_id, method = EXCLUDED.method,
                   confidence = EXCLUDED.confidence, detail = EXCLUDED.detail,
                   last_detected = EXCLUDED.last_detected,
                   first_detected = CASE WHEN server_links.main_server_id = EXCLUDED.main_server_id
                                         THEN server_links.first_detected
                                         ELSE EXCLUDED.first_detected END""",
            [(sid, l.main_id, l.method, l.confidence, l.detail, now, now) for sid, l in links.items()],
        )
    conn.commit()

    summary = {"servers": len(facts), "duplicates": len(links),
               "duplicate_methods": dict(Counter(l.method for l in links.values())),
               "scores": dict(buckets)}
    log.info("Trust analysis: %s", summary)
    return summary


def set_override(conn, address: str, value: str | None) -> int:
    """Mark a server 'genuine' or 'fake' by hand (None clears it). Returns rows changed."""
    ip, _, port = address.rpartition(":")
    with conn.cursor() as cur:
        # Accept the query port or the game port (the one players join with).
        cur.execute("UPDATE servers SET override = %s WHERE ip = %s::inet AND query_port = %s",
                    (value, ip, int(port)))
        n = cur.rowcount
        if n == 0:
            cur.execute("UPDATE servers SET override = %s WHERE ip = %s::inet AND game_port = %s",
                        (value, ip, int(port)))
            n = cur.rowcount
    conn.commit()
    return n
