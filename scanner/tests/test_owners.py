"""Server owners: Steam sign-in, codes, proof (owners.py, owner_api.py), against the test database."""
import datetime as dt
import os
from urllib.parse import parse_qs, urlsplit

import pytest

from launcherdb import owners

URL = os.environ.get("TEST_DATABASE_URL")
db_test = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")
WEB = "https://www.gamehubdb.io"
O = {"Origin": WEB}
ALICE, BOB = 76561198000000001, 76561198000000002


def test_codes_are_found_in_names():
    c = owners.new_code()
    assert owners.codes_in(f"My Server [{c}] 5x") == {c}
    assert owners.codes_in(f"my server {c.lower()}") == owners.codes_in(f"X|{c.replace('-', '')}|") == {c}
    assert owners.codes_in(f"My Server {c}X") == owners.codes_in(f"A{c}") == owners.codes_in(None) == set()
    assert owners.codes_in("GH-22222 GH-33333") == {"GH-22222", "GH-33333"}


@pytest.fixture
def world(monkeypatch):
    from fastapi.testclient import TestClient

    from launcherdb import a2s, api, config, current, db, owner_api, steam
    from launcherdb.scan import Result, _write_results
    monkeypatch.setattr(config, "DATABASE_URL", URL)
    monkeypatch.setenv("API_OWNER_KEY", "ldb_owner-test-key-0123456789")
    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute("""DROP SCHEMA public CASCADE; CREATE SCHEMA public; DROP SCHEMA IF EXISTS owners CASCADE;
                       DROP SCHEMA IF EXISTS rust CASCADE; DROP SCHEMA IF EXISTS sdtd CASCADE; DROP SCHEMA IF EXISTS scum CASCADE""")
    conn.commit()
    db.init_schema(conn)
    assert owners.seen(conn, [(1, "GH-22222")]) == 0          # scanners start before the API has made the tables
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    rows = []
    for i, name in enumerate(["One", "Two"]):
        ls = steam.ListedServer("10.0.0.1", 27016 + i, 2302 + i * 100, str(i), name, "enoch", "1.30", 5, 60, "battleye,privHive")
        rows.append(Result(ls, a2s.ServerInfo(name, "enoch", "dayz", "DayZ", 0, 5, 60, 0, "d", "l", False, True, "1.30",
                                              game_port=2302 + i * 100, keywords="battleye,privHive", rtt_ms=20)))
    _write_results(conn, rows, now, with_mods=False)
    current.refresh(conn)
    conn.commit()
    api.KEYS.__init__()
    api._cache.clear()
    owner_api._hits.clear()

    class World:
        steam_says = True
        asked: list = []
        names = {27016: "One", 27017: "Two"}

        def browser(self):
            return TestClient(api.app, base_url="https://api.gamehubdb.io", follow_redirects=False)

        def answer(self, b, steam_id=ALICE, next="/owners/?a=1", **change):
            """What Steam sends the browser back with, after /login."""
            q = parse_qs(urlsplit(b.get("/v1/owner/login", params={"next": next}).headers["location"]).query)
            t = dt.datetime.now(dt.timezone.utc)
            who = f"https://steamcommunity.com/openid/id/{steam_id}"
            p = {"state": parse_qs(urlsplit(q["openid.return_to"][0]).query)["state"][0],
                 "openid.ns": owner_api.NS, "openid.mode": "id_res", "openid.op_endpoint": owner_api.STEAM,
                 "openid.claimed_id": who, "openid.identity": who, "openid.return_to": q["openid.return_to"][0],
                 "openid.response_nonce": f"{t:%Y-%m-%dT%H:%M:%SZ}{os.urandom(6).hex()}", "openid.assoc_handle": "1234567890",
                 "openid.signed": "signed,op_endpoint,claimed_id,identity,return_to,response_nonce,assoc_handle", "openid.sig": "x="}
            return p | change

        def sign_in(self, steam_id=ALICE):
            b = self.browser()
            r = b.get("/v1/owner/callback", params=self.answer(b, steam_id))
            assert r.headers["location"] == WEB + "/owners/?a=1&signin=ok", r.headers
            return b

    w = World()
    w.conn, w.now = conn, now
    monkeypatch.setattr(owner_api, "_ask_steam", lambda p: (w.asked.append(p), w.steam_says)[1])

    async def query(ip, port, timeout=0):
        if w.names[port] is None:
            raise a2s.A2SError("off")
        return a2s.ServerInfo(w.names[port], "enoch", "dayz", "DayZ", 0, 5, 60, 0, "d", "l", False, True, "1.30")
    monkeypatch.setattr(a2s, "query_info", query)
    monkeypatch.setattr(owner_api, "LOOK_EVERY", 0)
    with TestClient(api.app):
        yield w
    conn.close()


@db_test
def test_sign_in_and_out(world):
    b = world.browser()
    assert b.get("/v1/owner/me").json() == {"signedIn": False}
    b = world.sign_in()
    me = b.get("/v1/owner/me", headers=O)
    assert me.json() == {"signedIn": True, "steamId": str(ALICE), "servers": [], "claims": [], "coAdminOf": []}
    assert me.headers["access-control-allow-origin"] == WEB and me.headers["access-control-allow-credentials"] == "true"
    assert me.headers["cache-control"] == "no-store"
    token = b.cookies["__Host-gh_owner"]
    with world.conn.cursor() as cur:
        cur.execute("SELECT token_hash FROM owners.sessions")
        assert token not in cur.fetchone()[0]
    world.conn.commit()
    b.post("/v1/owner/logout", headers=O)
    b.cookies.set("__Host-gh_owner", token, domain="api.gamehubdb.io")
    assert b.get("/v1/owner/me").json() == {"signedIn": False}       # the old cookie is worth nothing


@db_test
def test_forged_sign_ins(world):
    from launcherdb import owner_api

    def tries(**change):
        b = world.browser()
        r = b.get("/v1/owner/callback", params=world.answer(b, **change))
        assert r.headers["location"].endswith("signin=failed"), change
        assert "__Host-gh_owner" not in b.cookies
    n = len(world.asked)
    evil = "https://evil.example/openid/id/76561198000000001"
    tries(**{"openid.claimed_id": evil, "openid.identity": evil})
    tries(**{"openid.claimed_id": f"https://steamcommunity.com/openid/id/{BOB}"})              # not the same as identity
    tries(**{"openid.op_endpoint": "https://evil.example/openid/login"})
    tries(**{"openid.return_to": "https://evil.example/"})
    tries(**{"openid.signed": "signed,op_endpoint,identity,return_to,response_nonce,assoc_handle"})
    tries(**{"openid.response_nonce": "2020-01-01T00:00:00Zabc"})
    tries(state="somebody else's")
    assert len(world.asked) == n                                       # none of these got as far as Steam
    world.steam_says = False
    tries()
    world.steam_says = True
    owner_api._hits.clear()
    b = world.browser()                                                # a parameter twice
    p = world.answer(b)
    assert b.get("/v1/owner/callback", params=[*p.items(), ("openid.claimed_id", p["openid.claimed_id"])]).headers["location"].endswith("failed")
    p = world.answer(b)                                                # an answer works once
    assert b.get("/v1/owner/callback", params=p).headers["location"].endswith("ok")
    b.cookies.set("__Host-gh_signin", f"{p['state']}|/", domain="api.gamehubdb.io")
    assert b.get("/v1/owner/callback", params=p).headers["location"].endswith("failed")
    assert [b.get("/v1/owner/login").status_code for _ in range(20)][-1] == 429


@db_test
def test_only_back_to_our_own_pages(world):
    from launcherdb.owner_api import _safe_next
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "/a\r\nX: 1", "", None, "/x@y"):
        assert _safe_next(bad) == "/"
    assert _safe_next("/de/owners/?a=1&b=2") == "/de/owners/?a=1&b=2"


@db_test
def test_other_websites_cannot_act(world):
    b = world.sign_in()
    for h in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "https://hub.gamehubdb.io"}):
        assert b.post("/v1/owner/claims", json={"game": "dayz", "address": "10.0.0.1:2302"}, headers=h).status_code == 403
        assert b.delete("/v1/owner/me", headers=h).status_code == 403
    r = b.get("/v1/owner/me", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    assert b.get("/v1/servers", headers={"Origin": "https://evil.example"}).headers["access-control-allow-origin"] in ("*", "https://evil.example")
    pre = b.options("/v1/owner/claims", headers=O | {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"})
    assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == WEB


@db_test
def test_claim_and_prove(world):
    a, b = world.sign_in(ALICE), world.sign_in(BOB)
    ask = lambda who, address, game="dayz": who.post("/v1/owner/claims", json={"game": game, "address": address}, headers=O)   # noqa: E731
    assert world.browser().post("/v1/owner/claims", json={"game": "dayz", "address": "10.0.0.1:2302"}, headers=O).status_code == 401
    assert ask(a, "10.0.0.9:2302").status_code == 404 and ask(a, "nonsense").status_code == ask(a, "10.0.0.1:1", "chess").status_code == 400
    c = ask(a, "10.0.0.1:2302").json()
    assert c["server"]["name"] == "One" and c["server"]["address"] == "10.0.0.1:2302" and c["canLookNow"]
    assert ask(a, "10.0.0.1:27016").json()["code"] == c["code"]        # the query port works too; same code again
    cb = ask(b, "10.0.0.1:2302").json()
    assert cb["code"] != c["code"]

    look = lambda who, cid: who.post(f"/v1/owner/claims/{cid}/look", headers=O)   # noqa: E731
    assert look(a, c["id"]).json() == {"proved": False, "why": "no_code", "name": "One"}
    assert look(b, c["id"]).status_code == 404                         # somebody else's claim
    world.names[27016] = f"One {c['code']}"
    assert look(b, cb["id"]).json()["proved"] is False                 # Alice's code is worth nothing to Bob
    world.names[27016] = None
    assert look(a, c["id"]).json() == {"proved": False, "why": "no_answer"}
    world.names[27016] = f"One [{c['code'].lower()}]"
    assert look(a, c["id"]).json() == {"proved": True}
    me = a.get("/v1/owner/me").json()
    assert [(s["name"], s["listed"], s["recheck"]) for s in me["servers"]] == [("One", True, None)] and me["claims"] == []
    assert ask(a, "10.0.0.1:2302").status_code == 409

    # Bob gets the server later and proves it, this time through a regular check: it is his alone
    ids = {me["servers"][0]["id"]: f"Bob's {cb['code']}"}
    assert owners.seen(world.conn, [(sid + 1, n) for sid, n in ids.items()]) == 0       # his code in another server's name
    assert owners.seen(world.conn, ids.items()) == 1
    assert a.get("/v1/owner/me").json()["servers"] == [] and len(b.get("/v1/owner/me").json()["servers"]) == 1

    H = {"X-API-Key": "ldb_owner-test-key-0123456789"}
    out = a.get("/v1/admin/owned-servers", headers=H).json()
    assert [s["steam_id"] for s in out["servers"]] == [str(BOB)] and out["accounts"] == 2
    sid = out["servers"][0]["server_id"]
    assert a.delete(f"/v1/owner/servers/dayz/{sid}", headers=O).status_code == 404
    assert a.delete(f"/v1/admin/owned-servers/dayz/{sid}").status_code == 401
    assert a.delete(f"/v1/admin/owned-servers/dayz/{sid}", headers=H).json() == {"released": True}


@db_test
def test_limits_expiry_and_deleting(world, monkeypatch):
    from launcherdb import owner_api
    a = world.sign_in()
    c = a.post("/v1/owner/claims", json={"game": "dayz", "address": "10.0.0.1:2302"}, headers=O).json()
    monkeypatch.setattr(owner_api, "MAX_CLAIMS", 1)
    assert a.post("/v1/owner/claims", json={"game": "dayz", "address": "10.0.0.1:2402"}, headers=O).status_code == 409
    monkeypatch.setattr(owner_api, "LOOK_EVERY", 15)
    assert [a.post(f"/v1/owner/claims/{c['id']}/look", headers=O).status_code for _ in range(2)] == [200, 429]
    with world.conn.cursor() as cur:
        cur.execute("UPDATE owners.claims SET expires_at = now() - interval '1 minute'")
    world.conn.commit()
    assert owners.seen(world.conn, [(c["server"]["id"], c["code"])]) == 0
    assert a.get("/v1/owner/me").json()["claims"] == []
    assert a.delete("/v1/owner/me", headers=O).json() == {"signedIn": False}
    with world.conn.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM owners.accounts) + (SELECT count(*) FROM owners.sessions) + (SELECT count(*) FROM owners.claims)")
        assert cur.fetchone()[0] == 0
    world.conn.commit()


@db_test
def test_a_new_tenant_has_to_prove_it(world):
    a = world.sign_in()
    for i, port in enumerate((2302, 2402)):
        c = a.post("/v1/owner/claims", json={"game": "dayz", "address": f"10.0.0.1:{port}"}, headers=O).json()
        assert owners.seen(world.conn, [(c["server"]["id"], c["code"])]) == 1
    one, two = (s["id"] for s in a.get("/v1/owner/me").json()["servers"])
    owners.tidy(world.conn, world.now)
    assert [s["recheck"] for s in a.get("/v1/owner/me").json()["servers"]] == [None, None]
    with world.conn.cursor() as cur:
        cur.execute("UPDATE owners.servers SET verified_at = now() - interval '60 days'")
        cur.execute("INSERT INTO server_handovers VALUES (%s, %s, 'resold', 'One', 'Else', '{map,mods}', 3), (%s, %s, 'renamed', 'Two', 'Zwei', '{map}', 0)",
                    (one, world.now.date(), two, world.now.date()))
    world.conn.commit()
    owners.tidy(world.conn, world.now + dt.timedelta(days=1))
    assert {s["id"]: s["recheck"] for s in a.get("/v1/owner/me").json()["servers"]} == {one: "new_tenant", two: None}
    owners.tidy(world.conn, world.now + dt.timedelta(days=40))
    assert {s["id"]: s["recheck"] for s in a.get("/v1/owner/me").json()["servers"]} == {one: "new_tenant", two: "gone"}
    c = a.post("/v1/owner/claims", json={"game": "dayz", "address": "10.0.0.1:2302"}, headers=O).json()      # proving it again
    assert owners.seen(world.conn, [(one, c["code"])]) == 1
    assert {s["id"]: s["recheck"] for s in a.get("/v1/owner/me").json()["servers"]}[one] is None
