"""The hosting market report for a calendar month (hub #16), on top of hosts.py's daily counts. Owner only.

Worked out once a day for the running month, and for the month before until GONE_FINAL days into the next one
(servers that went quiet can still come back). Kept in meta as hosts_month:YYYY-MM and logged as
LAUNCHERDB_HOSTS_MONTH. Same limits as hosts.py: seen from outside, so estimates, not the hosts' own figures.

  servers    average a day over the month's last 7 days, and over its first 7 (start). A month we only have part
             of uses shorter periods, so that the two never overlap (`window` days)
  players    average number of players online over the last period, on that host's servers
  new, gone, resold, moved_in, moved_out   the month's sums. Gone is only known up to `gone_until`

markdown() puts the games together in one readable report.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from . import config, db, hosts

log = logging.getLogger(__name__)

VERSION = "2"
TOP = 25
COLUMNS = ("host", "kind", "servers", "start", "with_players", "players", "new", "gone", "resold", "moved_in", "moved_out")
NAMES = {"dayz": "DayZ", "rust": "Rust", "7dtd": "7 Days to Die", "scum": "SCUM", "pz": "Project Zomboid", "asa": "ARK: Survival Ascended"}


def bounds(month: str) -> tuple[dt.date, dt.date]:
    y, m = map(int, month.split("-"))
    return dt.date(y, m, 1), dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)


def before(month: str) -> str:
    return (bounds(month)[0] - dt.timedelta(days=1)).strftime("%Y-%m")


def report(conn, month: str, today: dt.date) -> dict | None:
    a, b = bounds(month)
    b = min(b, today - dt.timedelta(days=1))
    with conn.cursor() as cur:
        cur.execute("SELECT min(date), max(date), count(DISTINCT date) FROM host_daily WHERE date BETWEEN %s AND %s", (a, b))
        a, b, n = cur.fetchone()
        if a is None:
            return None
        window = max(1, min(7, ((b - a).days + 1) // 2))
        week = dt.timedelta(days=window - 1)
        cur.execute("""
            WITH d AS (SELECT * FROM host_daily WHERE date BETWEEN %(a)s AND %(b)s),
            days AS (SELECT count(DISTINCT date) FILTER (WHERE date >= %(late)s)::float AS late,
                            count(DISTINCT date) FILTER (WHERE date <= %(early)s)::float AS early FROM d),
            p AS (SELECT host, sum(n) / (SELECT late FROM days) AS players FROM (
                      SELECT coalesce(i.provider, %(other)s) AS host, x.players_sum::float / x.checks AS n
                      FROM server_snapshots x JOIN servers s ON s.id = x.server_id LEFT JOIN ip_info i ON i.ip = s.ip
                      WHERE x.date BETWEEN %(late)s AND %(b)s AND x.checks > 0 AND s.excluded IS NULL AND s.main_server_id IS NULL
                        AND s.override IS DISTINCT FROM 'fake' AND coalesce(s.trust_score, 100) >= 50) y GROUP BY host)
            SELECT d.host, max(d.kind),
                   coalesce(sum(d.servers) FILTER (WHERE d.date >= %(late)s), 0) / max(days.late),
                   coalesce(sum(d.servers) FILTER (WHERE d.date <= %(early)s), 0) / max(days.early),
                   coalesce(sum(d.with_players) FILTER (WHERE d.date >= %(late)s), 0) / max(days.late), coalesce(max(p.players), 0),
                   sum(d.new)::int, coalesce(sum(d.gone), 0)::int, sum(d.resold)::int, sum(d.moved_in)::int, sum(d.moved_out)::int
            FROM d CROSS JOIN days LEFT JOIN p ON p.host = d.host GROUP BY d.host ORDER BY 3 DESC, 1""",
                    {"a": a, "b": b, "late": max(a, b - week), "early": min(b, a + week), "other": hosts.OTHER})
        rows = [[r[0], r[1], *(round(float(x)) for x in r[2:])] for r in cur.fetchall()]
        cur.execute("SELECT max(date) FROM host_daily WHERE date BETWEEN %s AND %s AND gone IS NOT NULL", (a, b))
        gone_until = cur.fetchone()[0]
        cur.execute("""SELECT coalesce(i.provider, %s), coalesce(j.provider, %s), count(*)::int FROM server_moves m
                       JOIN servers o ON o.id = m.old_id JOIN servers n ON n.id = m.new_id
                       LEFT JOIN ip_info i ON i.ip = o.ip LEFT JOIN ip_info j ON j.ip = n.ip
                       WHERE m.score >= %s AND m.old_returned IS NULL AND m.new_first_seen::date BETWEEN %s AND %s
                         AND i.provider IS DISTINCT FROM j.provider
                       GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2 LIMIT 10""", (hosts.OTHER, hosts.OTHER, hosts.MOVE_SCORE, a, b))
        switched = [list(r) for r in cur.fetchall()]
    return {"month": month, "from": a.isoformat(), "to": b.isoformat(), "days": n, "window": window, "gone_until": gone_until and gone_until.isoformat(),
            "columns": list(COLUMNS), "total": ["all", "", *(sum(r[k] for r in rows) for k in range(2, len(COLUMNS)))],
            "hosts": rows[:TOP], "hosts_seen": len(rows), "switched": switched}


def run_and_log(conn, now: dt.datetime) -> dict | None:
    """After hosts.run_and_log, at the day's first regular check. Never fails the check."""
    try:
        today, stamp = now.date(), f"{VERSION}:{now.date().isoformat()}"
        if db.meta_get(conn, "hosts_month_day") == stamp:
            return None
        month = (today - dt.timedelta(days=1)).strftime("%Y-%m")       # the month yesterday was in
        months = [month] + ([before(month)] if today.day <= hosts.GONE_FINAL + 2 else [])
        rep = None
        for m in months:
            r = report(conn, m, today)
            if r is None:
                continue
            r["computed"] = today.isoformat()
            db.meta_set(conn, f"hosts_month:{m}", json.dumps(r, separators=(",", ":"), ensure_ascii=False))
            log.info("LAUNCHERDB_HOSTS_MONTH %s", json.dumps({"game": config.GAME, **r}, separators=(",", ":"), ensure_ascii=False))
            rep = rep or r
        db.meta_set(conn, "hosts_month_day", stamp)
        return rep
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Monthly hosting report failed")
        return None


def _pct(a: float, b: float) -> str:
    return "" if not b else f"{round(100 * (a - b) / b):+d}%" if round(100 * (a - b) / b) else "0%"


def markdown(reports: dict[str, dict], month: str, top: int = 10) -> str:
    """One report for all games. reports: game -> report()."""
    title = bounds(month)[0].strftime("%B %Y")
    games = [g for g in sorted(reports, key=lambda g: -reports[g]["total"][2])]
    if not games:
        return f"# Game server hosting, {title}\n\nNo figures for this month."
    first, last = min(reports[g]["from"] for g in games), max(reports[g]["to"] for g in games)
    day = lambda s: f"{int(s[8:])} {dt.date.fromisoformat(s):%B}"      # noqa: E731
    out = [f"# Game server hosting, {title}", "",
           f"Covers {day(first)} to {day(last)}. Every figure is our own count of public servers from outside, not the hosts' own "
           "numbers: servers that aren't listed don't show, and resold or moved servers are estimates.", ""]
    combined: dict[str, list] = {}
    for g in [g for g in games if g != "asa"]:            # our ARK list is official servers and Nitrado's only
        for r in reports[g]["hosts"]:
            c = combined.setdefault(r[0], [r[1], 0, 0, 0, []])
            c[1] += r[2]; c[2] += r[3]; c[3] += r[5]; c[4].append(g)
    known = [(h, c) for h, c in combined.items() if h != hosts.OTHER]
    out += ["## All games together" + (", without ARK" if "asa" in games else ""), "", "| Host | Servers | Change | Players online | Games |", "| --- | --- | --- | --- | --- |"]
    out += [f"| {h} | {c[1]:,} | {_pct(c[1], c[2])} | {c[3]:,} | {len(c[4])} |" for h, c in sorted(known, key=lambda x: -x[1][1])[:15]]
    out.append("")
    for g in games:
        r = reports[g]
        t = dict(zip(r["columns"], r["total"]))
        o = dict(zip(r["columns"], next((x for x in r["hosts"] if x[0] == hosts.OTHER), ["", "", *[0] * len(r["total"])])))
        matched = max(1, t["servers"] - o["servers"])
        out += [f"## {NAMES[g]}", "",
                f"{t['servers']:,} servers, {t['players']:,} players online on average. {matched:,} servers matched to a host: "
                f"{t['new'] - o['new']:,} new, {t['gone'] - o['gone']:,} gone, {t['resold'] - o['resold']:,} addresses with a new customer.", ""]
        if g == "asa":
            out += ["Our ARK list only has official servers and those rented at Nitrado, so this says nothing about market share. "
                    "Rentals with a password only show while someone is playing, so changes also follow how busy the game is.", ""]
        out += [
                "| Host | Servers | Share | Change | Players online | New | Gone | Resold | Moved in / out |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for x in [x for x in r["hosts"] if x[0] != hosts.OTHER][:top]:
            v = dict(zip(r["columns"], x))
            out.append(f"| {v['host']} | {v['servers']:,} | {100 * v['servers'] / matched:.0f}% | {_pct(v['servers'], v['start'])} "
                       f"| {v['players']:,} | {v['new']:,} | {v['gone']:,} | {v['resold']:,} | {v['moved_in']} / {v['moved_out']} |")
        if o["servers"]:
            out += ["", f"The other {o['servers']:,} servers ({100 * o['servers'] / max(1, t['servers']):.0f}%) are on networks we can't match to a host. "
                    "Many of them seem to change address often, so their new and gone figures are left out."]
        moves = [m for m in r["switched"] if hosts.OTHER not in m[:2] and m[2] >= 3][:5]
        if moves:
            out += ["", "Most common switches: " + ", ".join(f"{a} to {b} ({n})" for a, b, n in moves) + "."]
        out.append("")
    gone = min((reports[g]["gone_until"] or first) for g in games)
    out += ["## How to read this", "",
            "- **Share** is out of the servers we could match to a host.",
            "- **Change** compares the average of the period's last days with its first days: "
            + ", ".join(f"{NAMES[g]} {reports[g]['window']}" for g in games) + " days each. Under 7 days, read it with care.",
            f"- **Gone** counts servers that stopped answering. It takes a few days to be sure, so it runs to {day(gone)}.",
            "- **Resold** means the same address now has a completely different server on it.",
            "- Hosts are recognised by who runs the IP address. Resellers show under the company they rent from.", "",
            "IP address data powered by [IPinfo](https://ipinfo.io), CC BY-SA 4.0."]
    return "\n".join(out)
