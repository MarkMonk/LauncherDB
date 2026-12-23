"""Daily DayZ mod report: which mods do well, which fade, and which go with busy servers.

Two halves:

1. Workshop health (Steam keeps each mod's whole life, so this needs no waiting):
   keep rate = current subscribers / lifetime subscribers (share of everyone who ever subscribed
   who still has it), compared by upkeep (time since the last update, updates per year), by the
   framework a mod depends on and by Workshop tag. Plus: popular mods with no update for two years,
   removed or banned mods still on servers, mods gaining subscribers fastest, and mods most often
   run out of date on servers (servers.mods_outdated, see mod_versions.py).

2. Mods on servers, with each network counted once: one owner with 100 servers would otherwise
   decide the result for "their" mods. Servers are joined into a network when they share a Discord
   invite, or share an IP or a brand word in the name AND most of their less common mods. A network
   is busy when its best server averaged 10+ players over the last 7 days (honest counts, as in
   busy.py). For mods on 30+ networks the report gives the busy share, the lift against all
   modded networks, and the lift with region taken out: each network is expected to be busy as
   often as networks in its region (region of its best server, as in the launcher feed), and the
   adjusted lift is busy networks / expected busy networks. Still a pattern, not a cause (map and
   server size are not taken out). Lowest-lift lists only mods where 3+ busy networks were
   expected, so a zero means something.
   Adds and drops: networks whose servers added or dropped each mod over the last 7 days.

Runs once a day after a DayZ check (scan.after_check). A short summary is logged as
LAUNCHERDB_MODREPORT; the full report is kept in meta 'mod_report' and owners read it at
GET /v1/dayz/admin/mod-report. The biggest networks come with how they were joined and example
names, so the grouping can be checked by eye.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import statistics
import time
from collections import Counter, defaultdict

from . import db
from .discord_invites import code_of
from .gamehub import region as region_of

log = logging.getLogger(__name__)

MIN_LIFETIME = 1000        # Workshop half: mods with at least this many lifetime subscribers
BUSY_PLAYERS = 10          # a network is busy when its best server averages this many players
WINDOW_DAYS = 7
MIN_NETWORKS = 30          # lift is only given for mods on at least this many networks
MIN_EXPECTED = 3.0         # lowest-lift lists need this many expected busy networks; highest need this many busy
COMMON_SHARE = 0.2         # mods on more than this share of servers are ignored when matching networks
SAME_MODS = 0.6            # Jaccard overlap of less common mods that joins two servers into a network
MAX_GROUP = 400            # brand / IP groups bigger than this are not paired (too generic)
TOP = 12
VERSION = 3                # a new version runs at the next check instead of waiting a day
CAP = 10000

STOPWORDS = set("""
dayz server servers the and with your for official community vanilla modded pvp pve pvpve
chernarus chernarusplus livonia enoch namalsk deerisle sakhal nasdara banov takistan esseker
new fresh wipe wiped wipes best only full free friendly noob noobs just play welcome season
solo duo trio squad squads group loot high low boosted hardcore survival survive roleplay
raid raiding base building trader traders keycards keycard expansion weekend discord dzsa
nitrado hosted host hosting first person third perspective 1pp 3pp 1st 3rd mods mod
europe america asia oceania east west north south central
""".split())

_TOKEN = re.compile(r"[a-z0-9]+")


def brand_of(name: str | None) -> str | None:
    """First distinctive word of a server name: 'Rearmed EU4 | Solo Duo' -> 'rearmed'."""
    for t in _TOKEN.findall((name or "").lower()):
        if len(t) >= 4 and not t.isdigit() and t not in STOPWORDS and not re.fullmatch(r"x\d+|\d+x|eu\d*|us\d*", t):
            return t
    return None


def _jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class _Union:
    def __init__(self, ids):
        self.p = {i: i for i in ids}

    def find(self, i):
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def join(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


SERVERS_SQL = """
WITH p AS (
    SELECT server_id,
           avg(LEAST(CASE WHEN list_verdict = 'confirmed' THEN a2s_players
                          ELSE LEAST(coalesce(a2s_players, steam_players), coalesce(steam_players, a2s_players)) END,
                     %(cap)s)) AS avg_players,
           avg(rtt_ms) AS rtt
    FROM player_checks
    WHERE checked_at > %(now)s - make_interval(days => %(days)s) AND online
    GROUP BY server_id
)
SELECT s.id, host(s.ip), s.current_name, s.discord, s.mod_ids, coalesce(p.avg_players, 0)::float,
       i.country, p.rtt::int
FROM servers s LEFT JOIN p ON p.server_id = s.id LEFT JOIN ip_info i ON i.ip = s.ip
WHERE s.excluded IS NULL AND s.main_server_id IS NULL AND s.override IS DISTINCT FROM 'fake'
  AND coalesce(s.trust_score, 100) >= 50
  AND s.last_seen > %(now)s - interval '2 days'
  AND cardinality(s.mod_ids) > 0
"""


def networks(servers: list[tuple], joins: list | None = None) -> dict[int, int]:
    """server id -> network id (the lowest server id in it). servers: (id, ip, name, discord, mod_ids, ...).
    joins, if given, gets (server_a, server_b, how) for every join that merged two groups."""
    use = Counter(m for s in servers for m in set(s[4] or []))
    limit = COMMON_SHARE * max(len(servers), 1)
    rare = {s[0]: frozenset(m for m in (s[4] or []) if use[m] <= limit) for s in servers}
    u = _Union([s[0] for s in servers])

    def join(a, b, how):
        if u.find(a) != u.find(b):
            u.join(a, b)
            if joins is not None:
                joins.append((a, b, how))
    by_discord, by_ip, by_brand = defaultdict(list), defaultdict(list), defaultdict(list)
    for sid, ip, name, discord, *_ in servers:
        code = code_of(discord) if discord else None
        if code:
            by_discord[code.lower()].append(sid)
        by_ip[ip].append(sid)
        b = brand_of(name)
        if b:
            by_brand[b].append(sid)
    for ids in by_discord.values():
        for other in ids[1:]:
            join(ids[0], other, "discord")
    for how, groups in (("same IP", by_ip), ("brand", by_brand)):
        for ids in groups.values():
            if len(ids) < 2 or len(ids) > MAX_GROUP:
                continue
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    if u.find(a) != u.find(b) and _jaccard(rare[a], rare[b]) >= SAME_MODS:
                        join(a, b, how)
    return {s[0]: u.find(s[0]) for s in servers}


def _median(xs):
    return round(statistics.median(xs), 3) if xs else None


def _bucket_stats(groups: dict[str, list[float]], order: list[str]) -> list[dict]:
    """groups: label -> keep rates"""
    return [{"group": label, "mods": len(groups[label]), "median_keep": _median(groups[label])}
            for label in order if groups.get(label)]


def _biggest(servers, net_of, joins, best, net_region, n: int = 5) -> list[dict]:
    """The n biggest networks, with how their servers were joined and example names, to check the
    grouping by eye."""
    members = defaultdict(list)
    for sid, ip, name, discord, _m, avg, *_ in servers:
        members[net_of[sid]].append((avg, name or "", ip, discord))
    how = defaultdict(Counter)
    for a, _b, h in joins:
        how[net_of[a]][h] += 1
    out = []
    for net, rows in sorted(members.items(), key=lambda x: -len(x[1]))[:n]:
        rows.sort(key=lambda r: -r[0])
        out.append({
            "servers": len(rows), "ips": len({r[2] for r in rows}), "region": net_region.get(net),
            "best_avg_players": round(best[net], 1), "joined_by": dict(how[net]),
            "brands": dict(Counter(brand_of(r[1]) for r in rows if brand_of(r[1])).most_common(5)),
            "discords": len({code_of(r[3]).lower() for r in rows if r[3] and code_of(r[3])}),
            "examples": [r[1][:80] for r in rows[:4]] + [r[1][:80] for r in rows[-2:]] if len(rows) > 6
            else [r[1][:80] for r in rows],
        })
    return out


def _servers_half(cur, now: dt.datetime) -> tuple[dict, dict[int, int], dict[int, set]]:
    cur.execute(SERVERS_SQL, {"now": now, "days": WINDOW_DAYS, "cap": CAP})
    servers = cur.fetchall()
    joins: list = []
    net_of = networks(servers, joins)
    best = defaultdict(float)
    net_mods: dict[int, set] = defaultdict(set)
    net_servers = Counter()
    net_region: dict[int, str] = {}
    for sid, _ip, _n, _d, mods, avg, country, rtt in servers:
        n = net_of[sid]
        if n not in net_region or avg > best[n]:
            net_region[n] = region_of(country, rtt)
        best[n] = max(best[n], avg)
        net_mods[n].update(mods or [])
        net_servers[n] += 1
    busy = {n for n, v in best.items() if v >= BUSY_PLAYERS}
    base = len(busy) / len(best) if best else 0
    reg_nets, reg_busy = Counter(net_region.values()), Counter(net_region[n] for n in busy)
    reg_base = {r: reg_busy[r] / c for r, c in reg_nets.items()}
    mod_nets: dict[int, set] = defaultdict(set)
    for n, mods in net_mods.items():
        for m in mods:
            mod_nets[m].add(n)
    mod_servers = Counter(m for s in servers for m in set(s[4] or []))
    sizes = Counter(net_servers.values())
    summary = {
        "servers": len(servers), "networks": len(best),
        "networks_of_2_plus": sum(v for k, v in sizes.items() if k >= 2),
        "biggest_networks": _biggest(servers, net_of, joins, best, net_region),
        "busy_networks": len(busy), "busy_share": round(base, 3),
        "by_region": [{"region": r, "networks": c, "busy_share": round(reg_base[r], 3)}
                      for r, c in reg_nets.most_common()],
    }
    rows = []
    for m, nets in mod_nets.items():
        if len(nets) >= MIN_NETWORKS:
            hit = len(nets & busy)
            expected = sum(reg_base[net_region[n]] for n in nets)
            rows.append({"mod_id": m, "networks": len(nets), "servers": mod_servers[m], "busy_networks": hit,
                         "busy_share": round(hit / len(nets), 3),
                         "lift": round(hit / len(nets) / base, 2) if base else None,
                         "expected_busy": round(expected, 1),
                         "lift_region_adjusted": round(hit / expected, 2) if expected else None,
                         "regions": dict(Counter(net_region[n] for n in nets).most_common(3))})
    return {"summary": summary, "mods": rows}, net_of, mod_nets


def _adds_drops(cur, now: dt.datetime, net_of: dict[int, int]) -> dict:
    """Per mod, networks whose servers added / dropped it between two days WINDOW_DAYS apart (or the
    first day we have, if less)."""
    cur.execute("SELECT max(LEAST(to_date, %s)) FROM server_mod_lists WHERE from_date <= %s AND mod_ids <> '{}'",
                (now.date() - dt.timedelta(days=1),) * 2)
    last = cur.fetchone()[0]
    if not last:
        return {}
    cur.execute("SELECT min(GREATEST(from_date, %s)) FROM server_mod_lists WHERE to_date >= %s AND mod_ids <> '{}'",
                (last - dt.timedelta(days=WINDOW_DAYS),) * 2)
    first = cur.fetchone()[0]
    if not first or first >= last:
        return {}
    cur.execute(
        """
        SELECT l.server_id, d.date, l.mod_ids FROM server_mod_lists l
        JOIN unnest(%s::date[]) AS d(date) ON d.date BETWEEN l.from_date AND l.to_date
        WHERE l.mod_ids <> '{}'
        """, ([first, last],))
    lists = defaultdict(dict)
    for sid, d, mods in cur.fetchall():
        lists[sid][d] = set(mods)
    added, dropped = defaultdict(set), defaultdict(set)
    for sid, by_date in lists.items():
        if sid not in net_of or first not in by_date or last not in by_date:
            continue
        for m in by_date[last] - by_date[first]:
            added[m].add(net_of[sid])
        for m in by_date[first] - by_date[last]:
            dropped[m].add(net_of[sid])
    mods = set(added) | set(dropped)
    net = {m: len(added[m]) - len(dropped[m]) for m in mods}
    return {"from": first.isoformat(), "to": last.isoformat(), "net": net,
            "added": {m: len(v) for m, v in added.items()}, "dropped": {m: len(v) for m, v in dropped.items()}}


def report(conn, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()
    with conn.cursor() as cur:
        servers_half, net_of, mod_nets = _servers_half(cur, now)

        cur.execute("""SELECT workshop_id, coalesce(nullif(title, ''), nullif(name_on_servers, ''), workshop_id::text),
                              subscribers, lifetime_subscribers, created_at, updated_at, status, tags
                       FROM mods""")
        mods = {r[0]: r for r in cur.fetchall()}
        title = {m: r[1] for m, r in mods.items()}

        cur.execute("SELECT mod_id, count(*) FROM mod_updates GROUP BY mod_id")
        n_updates = dict(cur.fetchall())
        cur.execute("SELECT mod_id, requires_mod_id FROM mod_dependencies")
        deps = defaultdict(set)
        for m, r in cur.fetchall():
            deps[m].add(r)

        cur.execute(
            """
            WITH r AS (SELECT min(date) AS a, max(date) AS b FROM mod_daily
                       WHERE date >= %s::date - %s)
            SELECT d1.mod_id, d0.subscribers, d1.subscribers, r.a, r.b
            FROM r JOIN mod_daily d0 ON d0.date = r.a JOIN mod_daily d1 ON d1.date = r.b AND d1.mod_id = d0.mod_id
            WHERE r.a < r.b
            """, (now.date(), WINDOW_DAYS))
        growth = cur.fetchall()

        cur.execute("""SELECT u.mod_id, s.id FROM servers s CROSS JOIN LATERAL unnest(s.mods_outdated) AS u(mod_id)
                       WHERE cardinality(s.mods_outdated) > 0""")
        outdated = defaultdict(set)
        for m, sid in cur.fetchall():
            if sid in net_of:
                outdated[m].add(net_of[sid])

        moves = _adds_drops(cur, now, net_of)

    def name(m):
        return title.get(m, str(m))

    def nets(m):
        return len(mod_nets.get(m, ()))

    # ---- Workshop health
    keep, by_age, by_pace, by_dep, by_tag = [], defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    dependents = Counter(r for ds in deps.values() for r in ds)
    frameworks = [m for m, _ in dependents.most_common(6)]
    for m, (_id, _t, subs, life, created, updated, status, tags) in mods.items():
        if not life or life < MIN_LIFETIME or subs is None or status not in (None, "public"):
            continue
        k = min(subs / life, 1.0)
        keep.append(k)
        age = (now - updated).days if updated else None
        by_age["under 3 months" if age is not None and age < 90 else
               "3-12 months" if age is not None and age < 365 else
               "1-2 years" if age is not None and age < 730 else "over 2 years"].append(k)
        if created:
            years = max((now - created).days / 365.25, 0.25)
            pace = n_updates.get(m, 0) / years
            by_pace["under 1 a year" if pace < 1 else "1-4 a year" if pace < 4 else
                    "4-12 a year" if pace < 12 else "over 12 a year"].append(k)
        hit = [f for f in frameworks if f in deps.get(m, ())]
        for f in hit:
            by_dep[name(f)].append(k)
        if not deps.get(m):
            by_dep["no dependencies"].append(k)
        for t in set(tags or []):
            by_tag[t].append(k)
    workshop = {
        "mods_counted": len(keep), "median_keep": _median(keep),
        "by_last_update": _bucket_stats(by_age, ["under 3 months", "3-12 months", "1-2 years", "over 2 years"]),
        "by_updates_per_year": _bucket_stats(by_pace, ["under 1 a year", "1-4 a year", "4-12 a year", "over 12 a year"]),
        "by_framework": _bucket_stats(by_dep, [name(f) for f in frameworks] + ["no dependencies"]),
        "by_tag": sorted(_bucket_stats(by_tag, sorted(by_tag)), key=lambda r: -r["mods"])[:10],
    }
    big = [(m, r) for m, r in mods.items() if (r[3] or 0) >= 10000 and r[2] is not None and r[6] in (None, "public")]
    ranked = sorted(big, key=lambda x: x[1][2] / x[1][3])
    workshop["best_kept"] = [{"mod_id": m, "title": r[1], "lifetime": r[3], "keep": round(r[2] / r[3], 3),
                              "networks": nets(m)} for m, r in ranked[::-1][:TOP]]
    workshop["worst_kept"] = [{"mod_id": m, "title": r[1], "lifetime": r[3], "keep": round(r[2] / r[3], 3),
                               "networks": nets(m)} for m, r in ranked[:TOP]]
    workshop["abandoned_but_used"] = [
        {"mod_id": m, "title": r[1], "last_update": r[5].date().isoformat(), "networks": nets(m)}
        for m, r in sorted(mods.items(), key=lambda x: -nets(x[0]))
        if r[5] and (now - r[5]).days > 730 and nets(m) >= 10][:TOP]
    gone = [(m, r) for m, r in mods.items() if r[6] in ("removed", "banned") and nets(m)]
    workshop["removed_but_used"] = {
        "mods": len(gone), "network_uses": sum(nets(m) for m, _ in gone),
        "top": [{"mod_id": m, "title": r[1], "status": r[6], "networks": nets(m)}
                for m, r in sorted(gone, key=lambda x: -nets(x[0]))[:TOP]]}
    rising = sorted(((m, a, b) for m, a, b, *_ in growth if a is not None and b is not None), key=lambda x: x[1] - x[2])
    workshop["rising"] = {
        "from": growth[0][3].isoformat() if growth else None, "to": growth[0][4].isoformat() if growth else None,
        "top": [{"mod_id": m, "title": name(m), "gained": b - a, "pct": round(100 * (b - a) / a, 1) if a else None,
                 "subscribers": b, "networks": nets(m)} for m, a, b in rising[:TOP]]}
    workshop["outdated_on_servers"] = [{"mod_id": m, "title": name(m), "networks": len(v)}
                                       for m, v in sorted(outdated.items(), key=lambda x: -len(x[1]))[:TOP]]

    # ---- Mods on servers
    rows = servers_half["mods"]
    for r in rows:
        r["title"] = name(r["mod_id"])
    on_servers = {
        **servers_half["summary"],
        "mods_on_30_plus_networks": len(rows),
        "most_used": sorted(rows, key=lambda r: -r["networks"])[:TOP],
        "highest_lift": sorted((r for r in rows if r["busy_networks"] >= MIN_EXPECTED),
                               key=lambda r: -(r["lift_region_adjusted"] or 0))[:TOP],
        "lowest_lift": sorted((r for r in rows if r["expected_busy"] >= MIN_EXPECTED),
                              key=lambda r: (r["lift_region_adjusted"] or 0))[:TOP],
    }
    if moves:
        net = moves["net"]
        on_servers["adds_and_drops"] = {
            "from": moves["from"], "to": moves["to"],
            "gaining": [{"mod_id": m, "title": name(m), "added": moves["added"].get(m, 0),
                         "dropped": moves["dropped"].get(m, 0)} for m in sorted(net, key=lambda m: -net[m])[:TOP]
                        if net[m] > 0],
            "losing": [{"mod_id": m, "title": name(m), "added": moves["added"].get(m, 0),
                        "dropped": moves["dropped"].get(m, 0)} for m in sorted(net, key=lambda m: net[m])[:TOP]
                       if net[m] < 0],
        }
    return {"generated_at": now.isoformat(), "version": VERSION, "seconds": round(time.monotonic() - t0, 1),
            "busy_means": f"best server averaged {BUSY_PLAYERS}+ players over {WINDOW_DAYS} days",
            "workshop": workshop, "on_servers": on_servers}


def due(conn, now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    last = db.meta_get(conn, "mod_report_at")
    if db.meta_get(conn, "mod_report_version") != str(VERSION):
        return True
    return not last or dt.datetime.fromisoformat(last) < now - dt.timedelta(hours=23)


def summary(rep: dict) -> dict:
    """A short version for the log (Docker splits log lines over 16 KB); the full report is in meta."""
    s, w = rep["on_servers"], rep["workshop"]

    def short(rows, n=5):
        return [f'{r["title"][:40]}: {r["busy_networks"]}/{r["expected_busy"]}' for r in rows[:n]]
    return {
        "generated_at": rep["generated_at"], "version": rep.get("version"), "seconds": rep["seconds"],
        "networks": {k: s[k] for k in ("servers", "networks", "networks_of_2_plus", "busy_networks", "busy_share")},
        "biggest_networks": [{k: b[k] for k in ("servers", "ips", "joined_by")} | {"brand": next(iter(b["brands"]), None)}
                             for b in s["biggest_networks"]],
        "busy_by_region": {r["region"]: r["busy_share"] for r in s["by_region"]},
        "most_with_busy (busy/expected)": short(s["highest_lift"]),
        "least_with_busy (busy/expected)": short(s["lowest_lift"]),
        "median_keep": w["median_keep"], "removed_but_used": w["removed_but_used"]["mods"],
        "full_report": "GET /v1/dayz/admin/mod-report",
    }


def run_and_log(conn, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    rep = report(conn, now)
    db.meta_set(conn, "mod_report", json.dumps(rep, separators=(",", ":"), default=str))
    db.meta_set(conn, "mod_report_at", now.isoformat())
    db.meta_set(conn, "mod_report_version", str(VERSION))
    log.info("LAUNCHERDB_MODREPORT %s", json.dumps(summary(rep), separators=(",", ":"), default=str))
    return rep


def latest(conn) -> dict | None:
    text = db.meta_get(conn, "mod_report")
    return json.loads(text) if text else None
