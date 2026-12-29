"""The API against a test database (TEST_DATABASE_URL), DayZ and Rust."""
import datetime as dt
import os

import pytest

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")
OWNER = "ldb_owner-test-key-0123456789"


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from launcherdb import a2s, api, config, current, db, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "DATABASE_URL", URL)
    monkeypatch.setenv("API_OWNER_KEY", OWNER)
    c = db.connect()
    with c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public; DROP SCHEMA IF EXISTS rust CASCADE; DROP SCHEMA IF EXISTS sdtd CASCADE; DROP SCHEMA IF EXISTS scum CASCADE;")
    c.commit()
    db.init_schema(c)

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    rows = []
    for i, (name, mp, players, kw) in enumerate([
        ("Busy Chernarus | discord.gg/busy | WIPE 05.12", "chernarusplus", 50, "battleye,privHive,mod,lqs3"),
        ("Quiet Livonia", "enoch", 2, "battleye,privHive"),
        ("Official DE 0123", "chernarusplus", 30, "battleye,no3rd"),
    ]):
        ls = steam.ListedServer(f"10.0.0.{i + 1}", 27016, 2302, str(i), name, mp, "1.30", players, 60, kw)
        info = a2s.ServerInfo(name, mp, "dayz", "DayZ", 0, players, 60, 0, "d", "l", False, True, "1.30",
                              game_port=2302, keywords=kw, rtt_ms=20)
        mods = [(1559212036, "CF"), (1564026768, "Community-Online-Tools")] if i == 0 else None
        rows.append(Result(ls, info, mods, "a2s" if mods else None))
    _write_results(c, rows, now, with_mods=True)
    with c.cursor() as cur:   # pretend phase 2 scored them
        cur.execute("UPDATE servers SET trust_score = CASE WHEN current_name LIKE 'Quiet%%' THEN 40 ELSE 95 END")
        cur.execute("""INSERT INTO check_totals (checked_at, kind, dim, value, servers, answered, with_players,
                                                 players, claimed_players, steam_players, queued)
                       VALUES (%s, 'community', 'all', '', 2, 2, 2, 52, 52, 52, 3),
                              (%s, 'official', 'all', '', 1, 1, 1, 30, 30, 30, 0),
                              (%s, 'community', 'map', 'Chernarus', 1, 1, 1, 50, 50, 50, 3)""", (now, now, now))
    c.commit()
    assert current.refresh(c) == 3
    # an empty Rust schema
    monkeypatch.setattr(config, "DB_SCHEMA", "rust")
    rc = db.connect()
    db.init_schema(rc)
    rc.close()
    monkeypatch.setattr(config, "DB_SCHEMA", "public")
    c.close()

    api.KEYS.__init__()
    api._cache.clear()
    api._health.update(at=0.0, body=None)
    with TestClient(api.app) as tc:
        yield tc


def H(key=OWNER):
    return {"X-API-Key": key}


def test_keys_are_required_and_checked(client):
    h = client.get("/v1/health").json()
    assert h["ok"] is True and h["games"]["dayz"]["problem"] is None and "version" in h and h["backup"] is None
    from launcherdb import api, config, db
    c = db.connect()
    with c.cursor() as cur:
        cur.execute("""INSERT INTO scan_runs (kind, finished_at, error) VALUES ('light', now(), 'StaleList: list stale: same as before'),
                       ('import', now(), NULL), ('light', now(), 'interrupted (scanner restarted)')""")
        cur.execute("INSERT INTO meta (key, value) VALUES ('backup_status', '{\"ok\": false}')")
    c.commit(); c.close()
    api._health.update(at=0.0)
    h = client.get("/v1/health").json()
    assert h["games"]["dayz"]["problem"] == "source_frozen" and h["backup"] == {"ok": False}
    r = client.get("/v1/dayz/servers")
    assert r.status_code == 401 and "API key" in r.json()["error"]
    assert client.get("/v1/dayz/servers", headers=H("ldb_nope")).status_code == 401
    assert client.get("/v1/dayz/servers", params={"key": OWNER}).status_code == 200   # ?key= works too


def test_servers_list_filters_sorts_and_etag(client):
    r = client.get("/v1/dayz/servers", headers=H())
    body = r.json()
    assert body["total"] == 2                                     # trust 40 is below the default 50
    assert [s["players"] for s in body["servers"]] == [50, 30]
    s = body["servers"][0]
    assert s["address"] == "10.0.0.1:2302" and s["map"] == "Chernarus" and s["mods"] == 2
    assert s["discord"] == "discord.gg/busy" and s["queue"] == 3
    assert client.get("/v1/dayz/servers", headers=H(), params={"min_trust": 0}).json()["total"] == 3
    assert client.get("/v1/dayz/servers", headers=H(), params={"official": True}).json()["total"] == 1
    assert client.get("/v1/dayz/servers", headers=H(), params={"search": "busy"}).json()["total"] == 1
    assert client.get("/v1/dayz/servers", headers=H(), params={"map": "chernarus"}).json()["total"] == 2
    assert client.get("/v1/dayz/servers", headers=H(), params={"sort": "bogus"}).status_code == 400
    # the same answer again: 304 with the ETag
    etag = r.headers["etag"]
    r2 = client.get("/v1/dayz/servers", headers={**H(), "If-None-Match": etag})
    assert r2.status_code == 304


def test_server_detail_free_and_owner(client):
    from launcherdb import api
    sid = client.get("/v1/dayz/servers", headers=H()).json()["servers"][0]["id"]
    made = client.post("/v1/admin/keys", headers=H(), json={"name": "test site", "per_minute": 3})
    assert made.status_code == 200
    free = made.json()["key"]
    assert free.startswith("ldb_")
    d = client.get(f"/v1/dayz/servers/{sid}", headers=H(free)).json()
    assert [m["title"] for m in d["mod_list"]] == ["CF", "Community-Online-Tools"]
    assert "owner" not in d                                        # free keys see public data only
    assert "trust_reasons" in client.get(f"/v1/dayz/servers/{sid}", headers=H()).json()["owner"]
    assert client.get("/v1/admin/keys", headers=H(free)).status_code == 403
    assert client.get("/v1/dayz/servers/999999", headers=H(free)).status_code == 404
    # per-minute limit (3): the fourth request is refused
    client.get("/v1/games", headers=H(free))
    assert client.get("/v1/games", headers=H(free)).status_code == 429
    api.KEYS.flush()
    used = client.get("/v1/admin/keys", headers=H()).json()["keys"]
    assert any(k["name"] == "test site" and k["requests_today"] == 3 for k in used)
    # revoke
    kid = made.json()["id"]
    assert client.delete(f"/v1/admin/keys/{kid}", headers=H()).status_code == 200
    api.KEYS.minute.clear()
    assert client.get("/v1/games", headers=H(free)).status_code == 401


def test_history_stats_mods_and_rust(client):
    sid = client.get("/v1/dayz/servers", headers=H()).json()["servers"][0]["id"]
    h = client.get(f"/v1/dayz/servers/{sid}/history", headers=H()).json()
    assert h["points"][0]["peak"] == 50
    assert client.get(f"/v1/dayz/servers/{sid}/history", headers=H(), params={"resolution": "check"}).json()[
        "points"][0]["players"] == 50
    st = client.get("/v1/dayz/stats", headers=H()).json()
    assert st["players"] == 82 and st["by_map"][0]["map"] == "Chernarus"
    assert len(client.get("/v1/dayz/stats/history", headers=H()).json()["points"]) == 1
    mods = client.get("/v1/dayz/mods", headers=H()).json()
    assert mods["total"] == 2 and mods["mods"][0]["servers"] == 1 and mods["mods"][0]["players"] == 50
    m = client.get("/v1/dayz/mods/1559212036", headers=H()).json()
    assert m["servers"][0]["id"] == sid
    # Rust: same endpoints, its own (empty) data; no mods
    assert client.get("/v1/rust/servers", headers=H()).json()["total"] == 0
    assert client.get("/v1/rust/mods", headers=H()).status_code == 404
    assert mods["mods"][0]["workshop_url"].endswith(str(mods["mods"][0]["id"]))
    assert client.get("/v1/asa/mods", headers=H()).status_code != 404       # ARK and Zomboid report mods
    assert client.get("/v1/pz/mods", headers=H()).status_code != 404
    assert client.get("/v1/rust/admin/mod-usage", headers=H()).status_code in (401, 403, 404)
    assert client.get("/v1/dayz/admin/hosts").status_code == 401
    assert client.get("/v1/dayz/admin/updates").status_code == 401
    assert client.get("/v1/dayz/admin/hosts/month").status_code == 401 and client.get("/v1/admin/hosting-report").status_code == 401
    assert client.get("/v1/dayz/admin/hosts/month?month=2026-12", headers=H()).json()["report"] is None
    assert client.get("/v1/dayz/admin/hosts/month?month=2026-13", headers=H()).status_code == 400
    assert "No figures" in client.get("/v1/admin/hosting-report", headers=H()).text
    assert client.get("/v1/dayz/admin/wipes").status_code == 401
    assert client.get("/v1/dayz/admin/wipes", headers=H()).json()["summary"] is None
    assert client.get("/v1/dayz/admin/updates", headers=H()).json()["checks"] == []
    r = client.get("/v1/dayz/admin/hosts", headers=H()).json()   # owner only
    assert r["summary"] is None and r["daily"] == [] and "ipinfo" in str(r["attribution"]).lower()
    assert client.get("/v1/dayz/admin/hosts", headers=H("ldb_wrong")).status_code in (401, 403)
    assert client.get("/v1/minecraft/servers", headers=H()).status_code == 404
    r = client.get("/v1/7dtd/servers", headers=H())               # no 7DTD scan yet: 503, not a crash
    assert r.status_code == 503 and "No data" in r.json()["error"]
    games = {g["game"]: g for g in client.get("/v1/games", headers=H()).json()["games"]}
    assert games["dayz"]["servers"] == 3 and games["rust"]["servers"] == 0
    assert client.get("/v1/dayz/admin/providers", headers=H()).status_code == 200


def test_docs_offer_key_authorisation(client):
    spec = client.get("/openapi.json").json()
    schemes = spec["components"]["securitySchemes"]
    assert {"type": "apiKey", "in": "header", "name": "X-API-Key"}.items() <= next(
        v for v in schemes.values() if v.get("in") == "header").items()
    assert client.get("/docs").status_code == 200


def test_changing_the_owner_key_revokes_the_old_one(client, monkeypatch):
    from launcherdb import api
    assert client.get("/v1/admin/usage", headers={"X-API-Key": OWNER}).status_code == 200
    made = client.post("/v1/admin/keys", json={"name": "site", "tier": "free"}, headers={"X-API-Key": OWNER})
    site_key = made.json()["key"]
    new = "ldb_owner-new-key-9876543210"
    monkeypatch.setenv("API_OWNER_KEY", new)
    api.ensure_owner_key()
    api.KEYS.load(force=True)
    assert client.get("/v1/admin/usage", headers={"X-API-Key": new}).status_code == 200
    assert client.get("/v1/admin/usage", headers={"X-API-Key": OWNER}).status_code in (401, 403)
    assert client.get("/v1/dayz/servers", headers={"X-API-Key": site_key}).status_code == 200   # other keys kept


def test_ipinfo_credit_in_docs_and_answers(client):
    h = {"X-API-Key": OWNER}
    spec = client.get("/openapi.json").json()
    assert "IP address data powered by IPinfo" in spec["info"]["description"]
    for path in ("/v1/games", "/v1/dayz/servers", "/v1/dayz/stats"):
        body = client.get(path, headers=h).json()
        assert body["attribution"]["ip_data"].startswith("IP address data powered by IPinfo"), path
    sid = client.get("/v1/dayz/servers", headers=h).json()["servers"][0]["id"]
    assert "attribution" in client.get(f"/v1/dayz/servers/{sid}", headers=h).json()


def test_gamehub_feed_shape_and_reports(client):
    import psycopg
    from launcherdb import config
    c = psycopg.connect(URL)
    with c.cursor() as cur:   # give the busy server a current mod list, DLC and Discord
        cur.execute("""UPDATE servers SET mod_ids = '{1559212036,1564026768}', dlcs = '{livonia}',
                              mods_checked_at = now(), last_populated = now(), discord = 'discord.gg/busy',
                              mods_outdated = '{1564026768}', restart_every_min = 240, restart_at_min = 60,
                              typical_players = '{1,1,2,3,5,8,13,21,34,55,40,20}'
                       WHERE current_name LIKE 'Busy%%'""")
        cur.execute("UPDATE mods SET title = 'CF', file_size = 538560, updated_at = now(), status = 'public' "
                    "WHERE workshop_id = 1559212036")
        cur.execute("UPDATE mods SET status = 'removed' WHERE workshop_id = 1564026768")
        cur.execute("""INSERT INTO discord_invites (link, code, guild_name, members, online, status, checked_at)
                       VALUES ('discord.gg/busy', 'busy', 'Busy Community', 1500, 400, 'ok', now())""")
    c.commit()
    from launcherdb import current
    current.refresh(c)
    c.close()
    from launcherdb import api
    api._feeds["dayz"]["at"] = 0
    r = client.get("/v1/servers")                      # no key needed
    assert r.status_code == 200 and "public" in r.headers["cache-control"]
    doc = r.json()
    assert set(doc) >= {"generatedAt", "servers", "modNames", "modSizes", "modUpdated", "modStatus"}
    busy = next(s for s in doc["servers"] if s["name"].startswith("Busy"))
    assert busy["address"] == "10.0.0.1:2302" and busy["queryPort"] == 27016
    assert busy["map"] == "chernarusplus" and busy["perspective"] == "3PP" and busy["battlEye"] is True
    assert busy["modIds"] == ["1559212036", "1564026768"] and busy["modsIncomplete"] is False
    assert busy["dlcs"] == ["livonia"]
    assert busy["discord"] == {"code": "busy", "name": "Busy Community", "members": 1500, "online": 400}
    assert busy["typicalPlayers"][9] == 55 and busy["busiestHourUtc"] == 18
    nxt = busy["nextRestartAt"] / 1000 - doc["generatedAt"] / 1000            # restarts 01:00, 05:00, ...
    assert 0 < nxt <= 240 * 60
    assert dt.datetime.fromtimestamp(busy["nextRestartAt"] / 1000, dt.timezone.utc).hour % 4 == 1
    assert busy["region"] in ("eu", "us-east", "us-west", "ru", "asia", "oce", "sa", "af")
    assert isinstance(busy["modsCheckedAt"], int) and isinstance(busy["lastPopulated"], int)
    assert doc["modNames"]["1559212036"] == "CF" and doc["modSizes"]["1559212036"] == 538560
    assert doc["modStatus"] == {"1564026768": "removed"}
    assert busy["modsOutdated"] == ["1564026768"]
    assert not any("modsOutdated" in s for s in doc["servers"] if not s["name"].startswith("Busy"))
    assert not any(s["name"].startswith("Quiet") for s in doc["servers"])     # trust 40 < 50: left out
    etag = r.headers["etag"]
    assert client.get("/v1/servers", headers={"If-None-Match": etag}).status_code == 304
    assert client.get("/v1/servers", headers={"If-None-Match": "W/" + etag}).status_code == 304

    assert client.post("/v1/servers/mods", json={"address": "1.2.3.4:2302", "modIds": ["1"]}).status_code == 202
    assert client.post("/v1/servers/mods", content=b"not json").status_code == 400
    c = psycopg.connect(URL)
    with c.cursor() as cur:
        cur.execute("SELECT body FROM public.launcher_reports")
        assert cur.fetchall() == [({"address": "1.2.3.4:2302", "modIds": ["1"]},)]
    c.close()


def test_dlcs_from_map():
    from launcherdb import gamehub
    assert gamehub.dlcs_for("Sakhal", None) == ["frostline"]
    assert gamehub.dlcs_for("nasdara", ["livonia"]) == ["badlands", "livonia"]
    assert gamehub.dlcs_for("chernarusplus", []) == [] and gamehub.dlcs_for("enoch", None) == []


def test_regions():
    from launcherdb import gamehub
    assert gamehub.region("DE", 30) == "eu" and gamehub.region(None, None) == "eu"
    assert gamehub.region("US", 90) == "us-east" and gamehub.region("US", 160) == "us-west"
    assert [gamehub.region(c, 50) for c in ("RU", "AU", "BR", "ZA", "JP")] == ["ru", "oce", "sa", "af", "asia"]


def test_public_stats_match_the_feed(client):
    from launcherdb import api
    api._feeds["dayz"]["at"] = 0
    api._stats["at"] = 0
    feed = client.get("/v1/servers").json()["servers"]
    r = client.get("/v1/stats")                         # no key needed
    assert r.status_code == 200 and "public" in r.headers["cache-control"]
    dayz = r.json()["games"]["dayz"]
    assert dayz["servers"] == len(feed)                  # the same servers as the launcher feed
    assert dayz["players"] == sum(s["players"] for s in feed)
    assert dayz["serversWithPlayers"] == sum(1 for s in feed if s["players"] > 0)
    assert dayz["peakPlayers24h"] >= dayz["players"] and isinstance(dayz["modsInUse"], int)
    assert client.get("/v1/stats", headers={"If-None-Match": r.headers["etag"]}).status_code == 304


def test_public_updates(client):
    import json

    from launcherdb import db
    r = client.get("/v1/stats/updates")             # no key needed, and no report yet
    assert r.status_code == 200 and r.json()["games"] == {}
    c = db.connect()
    db.meta_set(c, "updates_report", json.dumps({"computed": "2026-12-29", "history_from": "2026-12-08", "updates": [
        {"version": "1.2", "start": "2026-12-15", "hosts_day1": [["SlowHost", 30, 1.0, 2.0]]}]}))
    db.meta_set(c, "updates_live", json.dumps({"now": [["1.2", 30, 20, 100]], "progress": None}))
    c.close()
    r = client.get("/v1/stats/updates")
    assert r.json()["games"]["dayz"]["updates"] == [{"version": "1.2", "start": "2026-12-15"}] and "SlowHost" not in r.text
    assert r.json()["games"]["dayz"]["versions_now"] == [["1.2", 30, 20, 100]] and "rust" not in r.json()["games"]
    assert client.get("/v1/stats/updates", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert "SlowHost" in client.get("/v1/dayz/admin/updates", headers=H()).text


def test_public_new_maps(client):
    import json

    from launcherdb import config, db
    r = client.get("/v1/stats/new-maps")            # no key needed, and no report yet
    assert r.status_code == 200 and r.json()["maps"] == []
    c = db.connect()
    db.meta_set(c, "new_maps", json.dumps({"computed": "2026-12-29", "columns": ["day"], "history_from": "2026-12-08", "until": "2026-12-28",
                                           "launched": [{"map": "Krasna", "siblings": {"servers": 3}}],
                                           "spotted": [{"map": "Secret Isle"}], "returning": []}))
    c.close()
    r = client.get("/v1/stats/new-maps")
    assert r.json()["maps"] == [{"map": "Krasna"}] and "Secret" not in r.text and "public" in r.headers["cache-control"]
    assert client.get("/v1/stats/new-maps", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert client.get("/v1/dayz/admin/new-maps").status_code == 401
    assert client.get("/v1/dayz/admin/new-maps", headers=H()).json()["report"]["spotted"] == [{"map": "Secret Isle"}]
    assert config.DB_SCHEMA == "public"


def test_scum_launcher_feed(client):
    import json

    from launcherdb import api, config, db
    from launcherdb import gamehub
    config.DB_SCHEMA = "scum"
    try:
        c = db.connect()
        db.init_schema(c)
        with c.cursor() as cur:
            for i, (name, players, tags, trust, online) in enumerate([
                ("[EU] Wild PVE | x3 loot | discord.gg/wild", 35, ["pve", "loot:x3", "playstyle:2"], 80, True),
                ("SCUM Server Official EU Hardcore", 60, ["hardcore", "playstyle:0"], 100, True),
                ("Shady one", 90, [], 20, True),                      # below the trust filter
                ("Gone quiet", 0, [], 90, False),                     # not on the latest list
            ]):
                cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name)
                               VALUES ('scum', %s, 7002, 7002, now(), now(), %s) RETURNING id""",
                            (f"10.9.9.{i + 1}", name))
                sid = cur.fetchone()[0]
                cur.execute("""INSERT INTO server_current (server_id, checked_at, name, ip, game_port, query_port,
                                   online, players, max_players, version, official, tags, trust_score, country,
                                   settings, wipe_date, rtt_ms, password)
                               VALUES (%s, now(), %s, %s, 7002, 7002, %s, %s, 128, '1.3.6.4', %s, %s, %s, 'DE',
                                       '{"time": "18:09", "playstyle": "2"}', %s, 30, %s)""",
                            (sid, name, f"10.9.9.{i + 1}", online, players, "Official" in name, tags, trust,
                             dt.date(2026, 12, 12) if i == 0 else None, i == 0))
        c.commit()
        c.close()
    finally:
        config.DB_SCHEMA = "public"
    api._feeds["scum"]["at"] = 0

    r = client.get("/v1/servers?game=scum")
    assert r.status_code == 200 and "max-age=60" in r.headers["cache-control"] and "authorization" not in r.request.headers
    doc = json.loads(r.content)
    assert doc["game"] == "scum" and doc["attribution"] == api.ATTRIBUTION
    names = [s["name"] for s in doc["servers"]]
    assert names == ["SCUM Server Official EU Hardcore", "[EU] Wild PVE | x3 loot | discord.gg/wild"]
    wild = doc["servers"][1]
    assert wild["address"] == "10.9.9.1:7002" and wild["players"] == 35 and wild["maxPlayers"] == 128
    assert wild["playstyle"] == "pve" and wild["gameTime"] == "18:09" and wild["official"] is False
    assert wild["wipeDate"] == "2026-12-12" and wild["country"] == "DE" and wild["region"] == "eu"
    assert wild["tags"] == ["pve", "loot:x3"] and wild["trust"] == 80
    assert doc["servers"][0]["playstyle"] is None and doc["servers"][0]["official"] is True
    assert set(wild) >= {"id", "address", "name", "players", "maxPlayers", "version", "country", "official",
                         "playstyle", "gameTime", "trust", "wipeDate", "restartEveryMin"}
    assert [s["passwordProtected"] for s in doc["servers"]] == [False, True]
    assert gamehub.SCUM_PLAYSTYLES[0] == "pvp-pve"

    again = client.get("/v1/servers?game=scum", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
    assert client.get("/v1/servers?game=conan").status_code == 404
    assert json.loads(client.get("/v1/servers").content).get("modNames") is not None   # DayZ unchanged


def test_pz_launcher_feed(client):
    import json

    from launcherdb import api, config, db
    config.DB_SCHEMA = "pz"
    try:
        c = db.connect()
        db.init_schema(c)
        with c.cursor() as cur:
            cur.execute("DELETE FROM server_current")
            cur.execute("DELETE FROM servers WHERE ip << '10.8.8.0/24'")   # earlier runs of this test
            for i, (name, players, tags, trust, online, settings, pw) in enumerate([
                ("Knox Survivors | PvE | discord.gg/knox", 14,
                 ["build:42.13.1", "b42", "pve", "modded", "whitelist"], 90, True, '{"modCount": "12"}', False),
                ("Vanilla PvP", 30, ["build:42.13.1", "b42", "pvp", "vanilla"], 85, True, '{}', True),
                ("No keywords yet", 2, [], 70, True, None, False),     # light data only: flags unknown
                ("Shady one", 50, ["pvp"], 20, True, None, False),     # below the trust filter
                ("Gone quiet", 0, ["pve"], 90, False, None, False),    # not on the latest list
            ]):
                cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name)
                               VALUES ('pz', %s, 16261, 16261, now(), now(), %s) RETURNING id""",
                            (f"10.8.8.{i + 1}", name))
                sid = cur.fetchone()[0]
                cur.execute("""INSERT INTO server_current (server_id, checked_at, name, ip, game_port, query_port, map,
                                   online, players, max_players, version, password, tags, trust_score, country,
                                   settings, wipe_date, rtt_ms, discord)
                               VALUES (%s, now(), %s, %s, 16261, 16261, 'Muldraugh, KY', %s, %s, 32, '42.13.1', %s,
                                       %s, %s, 'US', %s, %s, 120, %s)""",
                            (sid, name, f"10.8.8.{i + 1}", online, players, pw, tags, trust, settings,
                             dt.date(2026, 12, 1) if i == 0 else None, "discord.gg/knox" if i == 0 else None))
        c.commit()
        c.close()
    finally:
        config.DB_SCHEMA = "public"
    api._feeds["pz"]["at"] = 0

    r = client.get("/v1/servers?game=pz")
    assert r.status_code == 200 and "max-age=60" in r.headers["cache-control"] and r.headers.get("etag")
    doc = json.loads(r.content)
    assert doc["game"] == "pz" and doc["attribution"] == api.ATTRIBUTION
    assert [s["name"] for s in doc["servers"]] == ["Vanilla PvP", "Knox Survivors | PvE | discord.gg/knox",
                                                   "No keywords yet"]
    pvp, knox, unknown = doc["servers"]
    assert knox["address"] == "10.8.8.1:16261" and knox["queryPort"] == 16261 and knox["map"] == "Muldraugh, KY"
    assert (knox["pvp"], knox["modded"], knox["whitelist"], knox["modCount"]) == (False, True, True, 12)
    assert knox["passwordProtected"] is False and knox["wipeDate"] == "2026-12-01" and knox["trust"] == 90
    assert knox["discord"] == {"code": "knox", "name": None}
    assert knox["tags"] == ["build:42.13.1", "b42", "pve", "modded", "whitelist"]
    assert (pvp["pvp"], pvp["modded"], pvp["whitelist"], pvp["modCount"]) == (True, False, False, None)
    assert pvp["passwordProtected"] is True
    assert (unknown["pvp"], unknown["modded"], unknown["whitelist"]) == (None, None, None)
    assert set(knox) >= {"id", "address", "queryPort", "name", "map", "players", "maxPlayers", "version", "country",
                         "region", "passwordProtected", "pvp", "modded", "whitelist", "modCount", "trust",
                         "wipeDate", "restartEveryMin", "discord", "lastPopulated", "tags"}
    assert "mods" not in knox and "description" not in knox
    assert client.get("/v1/servers?game=pz", headers={"If-None-Match": r.headers["etag"]}).status_code == 304


def test_asa_launcher_feed(client):
    import json

    from launcherdb import api, config, db
    config.DB_SCHEMA = "asa"
    try:
        c = db.connect()
        db.init_schema(c)
        with c.cursor() as cur:
            cur.execute("DELETE FROM server_current")
            cur.execute("DELETE FROM servers WHERE ip << '10.7.7.0/24'")
            rows = [
                ("EU-PVE-Dragontopia6600", "Dragontopia", 70, True, False, 100, True,
                 {"official": "1", "pve": "1", "battleye": "1", "platforms": "PC+PS5+XSX", "day": "63",
                  "mod_count": "0"}, ["official", "pve", "crossplay", "vanilla", "battleye"]),
                ("SquirtleArk.com PVE+ | discord.gg/squirtle", "Ragnarok", 40, False, False, 90, True,
                 {"official": "0", "pve": "1", "platforms": "PC", "cluster": "sq1", "mod_ids": "947033,935408",
                  "mod_count": "2"}, ["community", "pve", "pc-only", "modded", "cluster"]),
                ("Private rental", "The Island", 3, False, True, 80, True, {"official": "0"}, ["community"]),
                ("Gone", "The Island", 0, False, False, 90, False, {"official": "0"}, ["community"]),
            ]
            for i, (name, map_, players, official, pw, trust, online, settings, tags) in enumerate(rows):
                cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name)
                               VALUES ('asa', %s, 7777, 7777, now(), now(), %s) RETURNING id""",
                            (f"10.7.7.{i + 1}", name))
                sid = cur.fetchone()[0]
                cur.execute("""INSERT INTO server_current (server_id, checked_at, name, ip, game_port, query_port, map,
                                   online, players, max_players, version, password, official, tags, trust_score,
                                   country, settings, rtt_ms, discord)
                               VALUES (%s, now(), %s, %s, 7777, 7777, %s, %s, %s, 70, '103.5', %s, %s, %s, %s,
                                       'DE', %s, 40, %s)""",
                            (sid, name, f"10.7.7.{i + 1}", map_, online, players, pw, official, tags, trust,
                             json.dumps(settings), "discord.gg/squirtle" if i == 1 else None))
        c.commit()
        c.close()
    finally:
        config.DB_SCHEMA = "public"
    api._feeds["asa"]["at"] = 0

    r = client.get("/v1/servers?game=asa")
    assert r.status_code == 200 and "max-age=60" in r.headers["cache-control"]
    doc = json.loads(r.content)
    assert doc["game"] == "asa" and [s["name"] for s in doc["servers"]] == [
        "EU-PVE-Dragontopia6600", "SquirtleArk.com PVE+ | discord.gg/squirtle", "Private rental"]
    off, sq, rental = doc["servers"]
    assert off["official"] is True and off["pve"] is True and off["battleye"] is True and off["day"] == 63
    assert off["platforms"] == ["PC", "PS5", "XSX"] and off["modIds"] == [] and off["clusterId"] is None
    assert off["address"] == "10.7.7.1:7777" and off["map"] == "Dragontopia" and off["region"] == "eu"
    assert sq["official"] is False and sq["modIds"] == ["947033", "935408"] and sq["clusterId"] == "sq1"
    assert sq["battleye"] is None and sq["discord"] == {"code": "squirtle", "name": None}
    assert rental["passwordProtected"] is True and rental["pve"] is None and rental["platforms"] == []
    assert client.get("/v1/servers?game=asa", headers={"If-None-Match": r.headers["etag"]}).status_code == 304


def test_public_server_history(client):
    import psycopg

    from launcherdb import api
    api._history.clear(); api._history_hits.clear()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with psycopg.connect(URL) as c, c.cursor() as cur:
        cur.execute("SELECT id, current_name FROM servers")
        ids = {n.split()[0]: i for i, n in cur.fetchall()}
        cur.execute("DELETE FROM player_checks")
        for age, steam, own, online, verdict in (
            (dt.timedelta(hours=1), 40, 42, True, "confirmed"), (dt.timedelta(hours=3), 5, 120, True, "fake"),
            (dt.timedelta(hours=5), None, None, False, None), (dt.timedelta(days=3), 58, 58, True, None),
            (dt.timedelta(days=10), 20, 20, True, None), (dt.timedelta(days=40), 60, 60, True, None),
        ):
            cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players,
                               max_players, online, list_verdict) VALUES (%s, %s, %s, %s, 60, %s, %s)""",
                        (ids["Busy"], now - age, steam, own, online, verdict))
    url = f"/v1/servers/{ids['Busy']}/history"
    r = client.get(url)                                       # no key needed, 7 days by default
    assert r.status_code == 200 and r.headers["cache-control"].startswith("public, max-age=600")
    doc = r.json()
    assert set(doc) == {"id", "game", "points", "daily", "peak24h", "uptime", "generatedAt"} and doc["id"] == ids["Busy"]
    assert [p["players"] for p in doc["points"]] == [58, 0, 5, 42]      # faked 120 counted as Steam's 5
    assert [p.get("online") for p in doc["points"]] == [None, False, None, None]
    assert doc["points"][-1] == {"t": int((now - dt.timedelta(hours=1)).timestamp() * 1000), "players": 42,
                                 "maxPlayers": 60}
    assert doc["peak24h"] == 42
    peaks = {d["date"]: d["peak"] for d in doc["daily"]}
    assert peaks[(now - dt.timedelta(days=10)).date().isoformat()] == 20 and max(peaks.values()) == 58
    assert set(doc["daily"][0]) == {"date", "avg", "peak"}
    assert len(client.get(url + "?days=14").json()["points"]) == 5
    assert len(client.get(url + "?days=1").json()["points"]) == 3
    with psycopg.connect(URL) as c, c.cursor() as cur:        # a quick check in between (quick.py)
        cur.execute("INSERT INTO quick_checks VALUES (%s, %s, 55, 60)", (ids["Busy"], now - dt.timedelta(hours=2)))
    api._history.clear()
    r = client.get(url)
    assert [p["players"] for p in r.json()["points"]] == [58, 0, 5, 55, 42] and r.json()["peak24h"] == 55
    with psycopg.connect(URL) as c, c.cursor() as cur:        # 10-minute checks: all of them for a day,
        base = (now - dt.timedelta(hours=4)).replace(minute=0, second=0, microsecond=0)
        for m, n in ((1, 50), (11, 51), (21, 52)):            # one per half hour for longer
            cur.execute("INSERT INTO quick_checks VALUES (%s, %s, %s, 60)", (ids["Busy"], base + dt.timedelta(minutes=m), n))
    api._history.clear()
    assert {50, 51, 52} <= {p["players"] for p in client.get(url + "?days=1").json()["points"]}
    week = [p["players"] for p in client.get(url).json()["points"]]
    assert 52 in week and not {50, 51} & set(week)
    with psycopg.connect(URL) as c, c.cursor() as cur:
        cur.execute("DELETE FROM quick_checks WHERE players IN (50, 51, 52)")
    api._history.clear()
    assert doc["uptime"] is None                              # not tracked yet
    with psycopg.connect(URL) as c, c.cursor() as cur:
        cur.execute("INSERT INTO server_uptime (server_id, since) VALUES (%s, %s)", (ids["Busy"], now - dt.timedelta(days=10)))
        cur.execute("INSERT INTO server_outages VALUES (%s, %s, %s)",
                    (ids["Busy"], now - dt.timedelta(days=3), now - dt.timedelta(days=2)))
    api._history.clear()
    up = client.get(url).json()["uptime"]
    assert (up["percent1d"], up["daysCovered"], up["outages30d"], up["basis"]) == (100, 10, 1, "answers")
    assert abs(up["percent7d"] - 85.71) < 0.02 and abs(up["percent30d"] - 90) < 0.02
    assert up["lastOutage"]["minutes"] == 1440
    with psycopg.connect(URL) as c, c.cursor() as cur:
        cur.execute("DELETE FROM server_uptime"); cur.execute("DELETE FROM server_outages")
    api._history.clear()
    r = client.get(url)
    etag = r.headers["etag"]
    api._history.clear()                                      # rebuilt later: same data, same ETag
    assert client.get(url, headers={"If-None-Match": "W/" + etag}).status_code == 304
    assert client.get(url + "?days=30").status_code == 400
    assert client.get(url + "?game=conan").status_code == 404
    assert client.get("/v1/servers/999999/history?game=rust").status_code == 404
    assert client.get("/v1/servers/999999/history").status_code == 404
    assert client.get(f"/v1/servers/{ids['Quiet']}/history").status_code == 404   # trust 40: not in the feed
    assert client.get(f"/v1/dayz/servers/{ids['Busy']}/history").status_code == 401  # keyed one unchanged
    api._history_hits.clear()
    codes = [client.get(url).status_code for _ in range(api.HISTORY_PER_MINUTE + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}


def test_rust_and_7dtd_launcher_feeds(client):
    import json

    from launcherdb import api, config, db, gamehub, rust_tags
    kw = "mp200,cp150,qp12,v2636,^m^v,^o^z,EU,born1795712288,gmsoftcore,ts16"
    parsed = rust_tags.parse(kw, "Big 2x | EU")
    assert parsed.team_limit == 16 and "team:16" in parsed.tags
    rows = {
        "rust": [("Big 2x | EU", 150, parsed.tags, 90, True, None), ("Plain", 10, [], 80, True, None),
                 ("Shady", 99, [], 20, True, None), ("Gone", 0, [], 90, False, None)],
        "sdtd": [("Undead 7", 9, ["language:english", "difficulty:3", "pvp:no_killing", "eac"], 90, True, "{}"),
                 ("No rules", 2, [], 90, True, None)],
    }
    ids = {}
    try:
        for n, (schema, servers) in enumerate(rows.items()):
            config.DB_SCHEMA = schema
            c = db.connect()
            db.init_schema(c)
            with c.cursor() as cur:
                cur.execute("DELETE FROM server_current")
                for i, (name, players, tags, trust, online, settings) in enumerate(servers):
                    ip = f"10.6.{n}.{i + 1}"
                    cur.execute("DELETE FROM servers WHERE ip = %s", (ip,))
                    cur.execute("""INSERT INTO servers (game, ip, query_port, game_port, first_seen, last_seen, current_name)
                                   VALUES (%s, %s, 28017, 28015, now(), now(), %s) RETURNING id""", (schema, ip, name))
                    ids[name] = cur.fetchone()[0]
                    cur.execute("""INSERT INTO server_current (server_id, checked_at, name, ip, game_port, query_port,
                                       map, online, players, max_players, queue, version, password, official, tags,
                                       trust_score, country, settings, wiped_at, rtt_ms)
                                   VALUES (%s, now(), %s, %s, 28015, 28017, 'Map', %s, %s, 200, 12, '2636', false,
                                           false, %s, %s, 'DE', %s, %s, 30)""",
                                (ids[name], name, ip, online, players, tags, trust, settings, parsed.born))
                    cur.execute("""INSERT INTO player_checks (server_id, checked_at, steam_players, a2s_players,
                                       max_players, online) VALUES (%s, now(), %s, %s, 200, true)""",
                                (ids[name], players, players))
            c.commit()
            c.close()
    finally:
        config.DB_SCHEMA = "public"
    for g in ("rust", "7dtd"):
        api._feeds[g]["at"] = 0
    api._history.clear(); api._history_hits.clear()

    doc = json.loads(client.get("/v1/servers?game=rust").content)
    assert doc["game"] == "rust" and [s["name"] for s in doc["servers"]] == ["Big 2x | EU", "Plain"]
    big, plain = doc["servers"]
    assert big["address"] == "10.6.0.1:28015" and big["queryPort"] == 28017 and big["queue"] == 12
    assert big["rust"] == {"lastWipe": 1795712288000, "nextWipe": None, "nextWipeFrom": None, "wipeCycle": "monthly", "teamLimit": 16, "gatherRate": 2,
                           "modes": ["vanilla", "softcore", "modded"], "region": "EU", "queue": 12}
    assert plain["rust"]["teamLimit"] is None and plain["rust"]["gatherRate"] is None and plain["rust"]["modes"] == []

    config.DB_SCHEMA = "rust"
    c = db.connect()
    with c.cursor() as cur:
        cur.execute("INSERT INTO rust_details (server_id, changed_at, description, world_seed) VALUES (%s, now(), 'Hello', 7)",
                    (ids["Big 2x | EU"],))
        cur.execute("""INSERT INTO rust_performance VALUES (%s, '2026-12-14', 2, 30, 60, 90, 1000, 500, 900, now())""",
                    (ids["Big 2x | EU"],))
    c.commit(); c.close()
    config.DB_SCHEMA = "public"
    one = client.get(f"/v1/rust/servers/{ids['Big 2x | EU']}", headers=H()).json()
    assert one["details"]["description"] == "Hello" and one["details"]["world_seed"] == 7
    assert one["owner"]["performance"][0]["fps_average"] == 45 and "performance" not in one
    assert client.get(f"/v1/rust/servers/{ids['Plain']}", headers=H()).json()["details"] is None

    doc = json.loads(client.get("/v1/servers?game=7dtd").content)
    undead, norules = doc["servers"]
    assert doc["game"] == "7dtd" and undead["difficulty"] == 3 and undead["pvpMode"] == "no_killing"
    assert (undead["eac"], undead["crossplay"], undead["language"]) == (True, False, "english")
    assert (norules["eac"], norules["crossplay"], norules["modded"], norules["difficulty"]) == (None,) * 4
    assert "sevenDays" not in undead
    assert gamehub.sdtd_out({"server_id": 1, "ip": "1.1.1.1", "game_port": 2, "query_port": 2, "name": "x", "map": "m",
                             "players": 1, "max_players": 8, "version": "1", "country": None, "rtt_ms": None,
                             "password": None, "trust_score": 90, "wipe_date": None, "restart_every_min": None,
                             "restart_at_min": None, "last_populated": None, "tags": None, "discord": None,
                             "has_settings": False, "list_info": {"day": 14}})["sevenDays"] == {"day": 14}
    for g, name, n in (("rust", "Big 2x | EU", 150), ("7dtd", "Undead 7", 9)):
        h = client.get(f"/v1/servers/{ids[name]}/history?game={g}")
        assert h.status_code == 200 and h.json()["peak24h"] == n and h.json()["game"] == g
    assert client.get(f"/v1/servers/{ids['Shady']}/history?game=rust").status_code == 404
    assert [gamehub.gather_rate(x) for x in ("EU x10 Solo", "1.5x fun", "Max 3", "Rusty 1000x")] == [10, 1.5, None, 1000]
