"""What owners write about their servers (owner_pages.py)."""
import datetime as dt

import pytest

from launcherdb import owner_pages as op
from launcherdb import owners
from test_owners import ALICE, BOB, O, db_test, world  # noqa: F401

NOW = dt.datetime(2026, 12, 30, 20, tzinfo=dt.timezone.utc)
H = {"X-API-Key": "ldb_owner-test-key-0123456789"}
CAROL = 76561198000000003


def test_a_good_page_is_kept():
    page = {"description": "Hello\r\n\r\n\r\n\r\nthere 👨‍👩‍👧 Привет", "rules": ["Be\nnice", "  ", "No\tcheats"],
            "links": {"website": " https://example.com/a?b=1 ", "discord": "https://discord.gg/abc", "youtube": "https://www.youtube.com/@x", "x": ""},
            "wipe": {"cycle": "monthly", "next": "2027-01-07T19:00:00+01:00", "note": "Map only"},
            "restarts": {"times": ["18:00", "06:00", "06:00"], "timezone": "Europe/London"},
            "styles": ["pve", "pve", "traders"], "languages": ["en", "de"]}
    assert op.clean(page, NOW) == {
        "description": "Hello\n\nthere 👨‍👩‍👧 Привет", "rules": ["Be nice", "No cheats"],
        "links": {"website": "https://example.com/a?b=1", "discord": "https://discord.gg/abc", "youtube": "https://www.youtube.com/@x"},
        "wipe": {"cycle": "monthly", "next": "2027-01-07T18:00:00Z", "note": "Map only"},
        "restarts": {"times": ["06:00", "18:00"], "timezone": "Europe/London"},
        "styles": ["pve", "traders"], "languages": ["en", "de"]}
    assert op.clean({}, NOW) == op.clean({"players": 100, "trust": 100, "links": {"evil": "x"}}, NOW) == {}


def test_hidden_characters_go():
    assert op.clean({"description": "a\u202eb\u0000c\u200bd\ufeff\ud800"}, NOW) == {"description": "abcd"}


@pytest.mark.parametrize("url", [
    "http://example.com", "javascript:alert(1)", "https://example.com:8443/", "https://user@example.com", "https://a:b@example.com",
    "https://127.0.0.1/", "https://[::1]/", "https://localhost", "https://example.com\\@evil.com", "https://exa mple.com", "https://",
    "https://example.com/\"onload", "https://example.com/\u202e", "https://example.com/\ud800", "https://exämple.com", "//example.com",
    "https://example.com:x/", "https://example.com/" + "a" * 300, 5, ["https://example.com"]])
def test_bad_links(url):
    with pytest.raises(op.Bad):
        op.clean({"links": {"website": url}}, NOW)


@pytest.mark.parametrize("page", [
    {"links": {"discord": "https://discord.gg.evil.com/x"}}, {"links": {"discord": "https://evildiscord.com/x"}}, {"links": ["a"]},
    {"description": "a" * 3001}, {"description": 5}, {"rules": ["a"] * 31}, {"rules": ["a" * 301]}, {"rules": "a"}, {"rules": [5]},
    {"styles": ["best"]}, {"styles": [["pve"]]}, {"styles": list(op.STYLES[:9])}, {"languages": ["english"]}, {"languages": [5]},
    {"wipe": {"next": "2027-01-07T19:00:00"}}, {"wipe": {"next": "2020-01-07T19:00:00Z"}}, {"wipe": {"next": "2099-01-07T19:00:00Z"}},
    {"wipe": {"next": "soon"}}, {"wipe": {"next": 5}}, {"wipe": {"cycle": "daily-ish"}}, {"wipe": "weekly"},
    {"restarts": {"times": ["6:00"], "timezone": "UTC"}}, {"restarts": {"times": ["24:00"], "timezone": "UTC"}},
    {"restarts": {"times": ["06:00"]}}, {"restarts": {"times": ["06:00"], "timezone": "../../etc/passwd"}},
    {"restarts": {"times": ["06:00"], "timezone": "Mars/Base"}}, {"restarts": {"times": [["06:00"]], "timezone": "UTC"}}])
def test_bad_pages(page):
    with pytest.raises(op.Bad):
        op.clean(page, NOW)


def own(world, b, port=2302):  # noqa: F811
    c = b.post("/v1/owner/claims", json={"game": "dayz", "address": f"10.0.0.1:{port}"}, headers=O).json()
    assert owners.seen(world.conn, [(c["server"]["id"], c["code"])]) == 1
    return c["server"]["id"]


def save(b, sid, version=0, headers=O, **page):
    return b.put(f"/v1/owner/servers/dayz/{sid}/page", json={"version": version, "page": page}, headers=headers)


def shown(world, sid, game="dayz"):  # noqa: F811
    r = world.browser().get(f"/v1/servers/{sid}/page", params={"game": game})
    assert r.status_code == 200, r.text
    return r.json()["page"]


def sql(world, q, *a):  # noqa: F811
    with world.conn.cursor() as cur:
        cur.execute(q, a)
        out = cur.fetchall() if cur.description else None
    world.conn.commit()
    return out


@db_test
def test_write_and_show(world):  # noqa: F811
    a, b = world.sign_in(ALICE), world.sign_in(BOB)
    sid = own(world, a)
    assert shown(world, sid) is None
    e = a.get(f"/v1/owner/servers/dayz/{sid}/page").json()
    assert (e["role"], e["version"], e["page"]) == ("owner", 0, {})
    before = world.browser().get("/v1/servers").json()
    r = save(a, sid, description="<b>Hi</b>", players=999, styles=["pvp"])
    assert r.status_code == 200 and r.json()["version"] == 1 and "players" not in r.json()["page"]
    page = shown(world, sid)
    assert page["description"] == "<b>Hi</b>" and page["styles"] == ["pvp"] and page["updatedAt"]
    assert world.browser().get("/v1/servers").json()["servers"] == before["servers"]            # the feed doesn't change
    assert save(a, sid, 0, description="old copy").status_code == 409
    bad = save(a, sid, 1, links={"website": "javascript:alert(1)"})
    assert bad.status_code == 400 and "https://" in bad.json()["error"]
    assert save(b, sid, 1, description="mine").status_code == 404
    assert b.get(f"/v1/owner/servers/dayz/{sid}/page").status_code == 404
    assert save(world.browser(), sid, 1, description="x").status_code == 401
    assert save(a, sid, 1, headers={"Origin": "https://evil.example"}, description="x").status_code == 403
    assert shown(world, sid)["description"] == "<b>Hi</b>"
    assert save(a, sid, 1).json()["version"] == 2 and shown(world, sid) is None                 # emptied
    pre = a.options(f"/v1/owner/servers/dayz/{sid}/page", headers=O | {"Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "content-type"})
    assert pre.status_code == 200
    r = world.browser().get(f"/v1/servers/{sid}/page", headers=O)
    assert r.headers["access-control-allow-origin"] == "*" and "max-age=60" in r.headers["cache-control"]
    get = world.browser().get
    assert get("/v1/servers/999999/page").status_code == get("/v1/servers/1/page?game=chess").status_code == 404
    assert "pve" in get("/v1/owner/page-options").json()["styles"]


@db_test
def test_an_old_wipe_is_not_shown(world):  # noqa: F811
    a = world.sign_in()
    sid = own(world, a)
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
    save(a, sid, wipe={"next": soon, "cycle": "weekly"}, description="x")
    assert set(shown(world, sid)["wipe"]) == {"next", "cycle"}
    sql(world, """UPDATE owners.pages SET content = jsonb_set(content, '{wipe}', '{"next": "2026-01-01T00:00:00Z"}')""")
    assert "wipe" not in shown(world, sid)


@db_test
def test_co_admins(world):  # noqa: F811
    a, b, c = world.sign_in(ALICE), world.sign_in(BOB), world.sign_in(CAROL)
    sid = own(world, a)
    base = f"/v1/owner/servers/dayz/{sid}"
    token = a.post(base + "/invites", headers=O).json()["token"]
    assert token not in str(sql(world, "SELECT * FROM owners.invites"))
    assert world.browser().post("/v1/owner/invites/look", json={"token": token}).json()["name"] == "One"
    accept = lambda who, t: who.post("/v1/owner/invites/accept", json={"token": t}, headers=O)   # noqa: E731
    assert accept(a, token).status_code == 409                          # the owner's own click doesn't use it up
    assert accept(world.browser(), token).status_code == 401
    assert accept(b, token).json() == {"ok": True, "game": "dayz", "id": sid}
    assert accept(c, token).status_code == accept(c, "x" * 32).status_code == 404

    me = b.get("/v1/owner/me").json()
    assert me["servers"] == [] and [s["id"] for s in me["coAdminOf"]] == [sid]
    assert save(b, sid, description="by Bob").json()["role"] == "admin"
    for r in (b.get(base + "/admins"), b.post(base + "/invites", headers=O), b.delete(base + "/invites", headers=O),
              b.delete(base + f"/admins/{BOB}", headers=O)):
        assert r.status_code == 403
    assert b.delete(base, headers=O).status_code == 404                 # can't give the server up
    assert [x["steamId"] for x in a.get(base + "/admins").json()["admins"]] == [str(BOB)]

    assert a.delete(base + f"/admins/{BOB}", headers=O).status_code == 200
    assert a.delete(base + "/admins/nonsense", headers=O).status_code == 404
    assert save(b, sid, 1, description="again").status_code == 404
    assert accept(b, a.post(base + "/invites", headers=O).json()["token"]).status_code == 200
    assert b.delete(base + "/admins/me", headers=O).status_code == 200  # leaves by himself
    t = a.post(base + "/invites", headers=O).json()["token"]
    a.delete(base + "/invites", headers=O)
    assert accept(b, t).status_code == 404
    t = a.post(base + "/invites", headers=O).json()["token"]
    sql(world, "UPDATE owners.invites SET expires_at = now() - interval '1 minute'")
    assert accept(b, t).status_code == 404
    assert shown(world, sid)["description"] == "by Bob"


@db_test
def test_a_page_goes_with_its_owner(world, monkeypatch):  # noqa: F811
    from launcherdb import owner_api
    a, b, c = world.sign_in(ALICE), world.sign_in(BOB), world.sign_in(CAROL)
    sid = own(world, a)
    base = f"/v1/owner/servers/dayz/{sid}"
    save(a, sid, description="Alice's")
    for who in (b, c):
        who.post("/v1/owner/invites/accept", json={"token": a.post(base + "/invites", headers=O).json()["token"]}, headers=O)
    left = a.post(base + "/invites", headers=O).json()["token"]

    sql(world, "UPDATE owners.servers SET recheck_since = now(), recheck_why = 'new_tenant'")
    assert shown(world, sid) is None and c.get("/v1/owner/me").json()["coAdminOf"] == []
    assert save(a, sid, 1, description="x").status_code == save(b, sid, 1, description="x").status_code == 409
    assert c.post("/v1/owner/invites/accept", json={"token": left}, headers=O).status_code == 404
    own(world, a)                                                       # Alice proves it again: all still there
    assert shown(world, sid)["description"] == "Alice's" and len(a.get(base + "/admins").json()["admins"]) == 2

    own(world, b)                                                       # Bob, a co-admin, proves it: his, and empty
    assert shown(world, sid) is None and save(a, sid, 1, description="x").status_code == save(c, sid, 0, description="x").status_code == 404
    assert b.get(base + "/admins").json() == {"admins": [], "openInvites": 0}
    assert b.get("/v1/owner/me").json()["coAdminOf"] == []
    save(b, sid, description="Bob's")
    owner_api._hits.clear()
    b.delete("/v1/owner/me", headers=O)
    assert shown(world, sid) is None and sql(world, "SELECT count(*) FROM owners.pages")[0][0] == 0


@db_test
def test_a_co_admin_deletes_their_account(world):  # noqa: F811
    a, b = world.sign_in(ALICE), world.sign_in(BOB)
    sid = own(world, a)
    b.post("/v1/owner/invites/accept", json={"token": a.post(f"/v1/owner/servers/dayz/{sid}/invites", headers=O).json()["token"]}, headers=O)
    save(b, sid, description="by Bob")
    b.delete("/v1/owner/me", headers=O)
    assert shown(world, sid)["description"] == "by Bob"                 # the page is the owner's
    assert sql(world, "SELECT updated_by FROM owners.pages") == [(None,)]


@db_test
def test_we_can_hide_a_page(world):  # noqa: F811
    a = world.sign_in()
    sid = own(world, a)
    save(a, sid, description="rude")
    path = f"/v1/admin/owner-pages/dayz/{sid}"
    assert a.post(path, json={"hidden": True}).status_code == 401
    assert a.post(path, json={"hidden": True, "why": "Insults"}, headers=H).json() == {"hidden": True}
    assert shown(world, sid) is None
    r = save(a, sid, 1, description="still rude").json()                # editing doesn't bring it back
    assert (r["hidden"], r["hiddenWhy"]) == (True, "Insults") and shown(world, sid) is None
    assert a.get("/v1/admin/owner-pages", headers=H).json()["pages"][0]["updated_by"] == str(ALICE)
    a.post(path, json={"hidden": False}, headers=H)
    assert shown(world, sid)["description"] == "still rude"
    assert a.post("/v1/admin/owner-pages/dayz/999", json={"hidden": True}, headers=H).status_code == 404


# ---------------------------------------------------------------- banners

def picture(size=(1600, 900), fmt="PNG", mode="RGB", noise=False, **kw):
    import io
    import os

    from PIL import Image
    im = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode))) if noise else Image.new(mode, size, "red" if mode == "RGB" else 0)
    out = io.BytesIO()
    im.save(out, fmt, **kw)
    return out.getvalue()


def test_banners_are_made_again():
    import io

    from PIL import Image

    from launcherdb import banners
    exif = Image.Exif()
    exif[0x010E] = "secret place"
    for raw in (picture(), picture(fmt="JPEG", exif=exif) + b"<script>secret</script>", picture((600, 150), "WEBP"), picture(mode="RGBA"),
                picture((3000, 750), noise=True)):
        out = banners.make(raw)
        im = Image.open(io.BytesIO(out))
        assert im.format == "WEBP" and im.size == (1200, 300) and not im.getexif() and b"secret" not in out
    assert len(banners.make(picture())) <= banners.TARGET
    exif = Image.Exif()
    exif[0x0112] = 6                                                   # taken upright: 900 wide, 1600 high
    assert banners.make(picture(fmt="JPEG", exif=exif))
    for bad in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"GIF89a" + b"0" * 50, picture()[:200], picture((599, 400)),
                picture((800, 149)), picture((5001, 5000), mode="L"), picture(fmt="GIF")):
        with pytest.raises(banners.BadPicture):
            banners.make(bad)


@db_test
def test_upload_a_banner(world):  # noqa: F811
    from launcherdb import owner_api
    a, b = world.sign_in(ALICE), world.sign_in(BOB)
    sid = own(world, a)
    base = f"/v1/owner/servers/dayz/{sid}"
    put = lambda who, raw, h=O: who.put(base + "/banner", content=raw, headers=h)   # noqa: E731
    r = put(a, picture())
    assert r.status_code == 200 and r.json()["version"] == 0, r.text
    url = r.json()["banner"]
    assert shown(world, sid)["banner"] == url                          # a banner alone is a page too
    img = world.browser().get(url)
    assert img.headers["content-type"] == "image/webp" and img.headers["x-content-type-options"] == "nosniff"
    assert save(a, sid, 0, description="text").json()["banner"] == url  # saving the text keeps it, and the other way round
    new = put(a, picture((1200, 300))).json()
    assert new["banner"] != url and new["version"] == 1 and new["page"] == {"description": "text"}
    assert world.browser().get(url).status_code == 404

    assert put(b, picture()).status_code == 404
    assert put(world.browser(), picture()).status_code == 401
    assert put(a, picture(), {"Origin": "https://evil.example"}).status_code == 403
    owner_api._hits.clear()
    assert put(a, b"not a picture").status_code == 400 and put(a, b"0" * (5 * 1024 * 1024 + 1)).status_code == 413
    assert shown(world, sid)["banner"] == new["banner"]

    path = f"/v1/admin/owner-pages/dayz/{sid}"
    a.post(path, json={"hidden": True}, headers=H)
    assert world.browser().get(new["banner"]).status_code == 404
    a.post(path, json={"hidden": False}, headers=H)
    assert a.delete(base + "/banner", headers=O).json()["banner"] is None and "banner" not in shown(world, sid)
    owner_api._hits.clear()
    last = put(a, picture()).json()["banner"]
    a.delete("/v1/owner/me", headers=O)
    assert world.browser().get(last).status_code == 404 and sql(world, "SELECT count(*) FROM owners.banners")[0][0] == 0
    assert [put(b, b"").status_code for _ in range(7)][-1] == 429
