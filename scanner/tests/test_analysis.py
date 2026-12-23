import datetime as dt
from collections import Counter

from launcherdb import analysis
from launcherdb.analysis import Context, ServerFacts

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
OLD = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)


def facts(id, ip="1.2.3.4", port=27016, **kw):
    base = dict(id=id, ip=ip, query_port=port, steam_id=None, name=f"Good Server {id}",
                map_name="Chernarus", version="1.28.159135", override=None, first_seen=OLD,
                last_answered=NOW, max_players=60, steam_players=10, a2s_players=10,
                checks_24h=12, answered_24h=12, inflated_24h=0, peak_24h=20,
                checks_7d=84, answered_7d=84, days_7d=7, mods=[1559212036])
    base.update(kw)
    return ServerFacts(**base)


def ctx(fs, since=OLD):
    return analysis.build_context(fs, NOW, since)


def test_normalize_name_drops_changing_parts():
    a = analysis.normalize_name("[EU] Hardcore PvP | 12:30 | Queue: 4 | 55/60")
    b = analysis.normalize_name("[EU] Hardcore PvP | 7:05 | Queue: 0 | 12/60")
    assert a == b == "eu hardcore pvp"


def test_fingerprint_ignores_mod_order_and_rejects_generic_names():
    a = facts(1, mods=[3, 1, 2])
    b = facts(2, mods=[1, 2, 3], name="Good Server 1")
    assert analysis.fingerprint(a) == analysis.fingerprint(b)
    assert analysis.fingerprint(facts(3, name="DayZ")) is None


def test_duplicates_by_steam_id_and_fingerprint():
    fs = [
        facts(1, steam_id="900", peak_24h=50),
        facts(2, ip="9.9.9.9", steam_id="900", peak_24h=0),            # same Steam ID elsewhere
        facts(3, name="Clone Farm", port=27016, peak_24h=0),
        facts(4, name="Clone Farm", port=27116, peak_24h=0),           # same IP, same fingerprint
        facts(5, name="Clone Farm", ip="1.2.3.99", peak_24h=0),        # same /24
        facts(6, name="Clone Farm", ip="8.8.8.8", peak_24h=0),         # other network: separate
        facts(7, name="Unrelated server"),
    ]
    prints = {f.id: analysis.fingerprint(f) for f in fs}
    links = analysis.find_duplicates(fs, prints)
    assert links[2].main_id == 1 and links[2].method == "steam_id" and links[2].confidence == 100
    assert {3, 4, 5} - set(links) and len({3, 4, 5} & set(links)) == 2
    main = ({3, 4, 5} - set(links)).pop()
    assert all(links[i].main_id == main for i in {3, 4, 5} - {main})
    assert 6 not in links and 7 not in links and 1 not in links


def test_main_server_is_the_busiest():
    fs = [facts(1, steam_id="7", peak_24h=3), facts(2, steam_id="7", peak_24h=40)]
    links = analysis.find_duplicates(fs, {f.id: None for f in fs})
    assert links == {1: analysis.Link(2, "steam_id", 100, links[1].detail)}


def test_healthy_server_scores_100():
    f = facts(1)
    assert analysis.score(f, ctx([f])) == (100, [])


def test_fake_signals():
    fs = [facts(1, steam_players=58, a2s_players=0, inflated_24h=10, answered_24h=12,
                version="1.25.1", peak_24h=0)]
    fs += [facts(i, ip="5.5.5.5", version="1.28.1") for i in range(2, 6)]
    s, reasons = analysis.score(fs[0], ctx(fs))
    codes = {r["code"] for r in reasons}
    assert codes >= {"inflated_players", "outdated_version", "empty_all_day"}
    assert s == 100 - 35 - 15 - 5


def test_not_answering_over_capacity_and_crowded_ip():
    crowd = [facts(i, ip="6.6.6.6", port=27000 + i, peak_24h=0, steam_players=0, a2s_players=0,
                   answered_24h=0, last_answered=None, checks_24h=12) for i in range(120)]
    s, reasons = analysis.score(crowd[0], ctx(crowd))
    assert {r["code"] for r in reasons} == {"not_answering", "crowded_ip_high"}
    full = facts(500, a2s_players=70, max_players=60)
    assert "over_capacity" in {r["code"] for r in analysis.score(full, ctx([full]))[1]}


def test_uptime_needs_history_and_new_server_needs_an_old_database():
    patchy = facts(1, checks_7d=84, answered_7d=30, days_7d=7)
    assert "low_uptime" in {r["code"] for r in analysis.score(patchy, ctx([patchy]))[1]}
    young = facts(2, checks_7d=24, answered_7d=5, days_7d=2)
    assert analysis.score(young, ctx([young]))[1] == []
    new = facts(3, first_seen=NOW - dt.timedelta(days=1))
    assert analysis.score(new, ctx([new], since=OLD))[1][0]["code"] == "new_server"
    assert analysis.score(new, ctx([new], since=NOW - dt.timedelta(days=2)))[1] == []


def test_overrides_win():
    bad = facts(1, answered_24h=0, last_answered=None)
    bad.override = "genuine"
    assert analysis.score(bad, ctx([bad]))[0] == 100
    bad.override = "fake"
    assert analysis.score(bad, ctx([bad]))[0] == 0


def test_inflation_direction():
    own_higher = facts(1, a2s_players=60, steam_players=4, inflated_24h=10, answered_24h=12)
    codes = {r["code"] for r in analysis.score(own_higher, ctx([own_higher]))[1]}
    assert "inflated_players" in codes
    steam_higher = facts(2, a2s_players=3, steam_players=40, steam_higher_24h=9, answered_24h=12)
    codes = {r["code"] for r in analysis.score(steam_higher, ctx([steam_higher]))[1]}
    assert codes == {"steam_count_higher"}


def test_player_list_settles_inflation():
    fake = facts(1, a2s_players=127, max_players=127, steam_players=0, inflated_24h=1, list_fake_24h=1)
    assert {r["code"] for r in analysis.score(fake, ctx([fake]))[1]} == {"fake_player_list"}
    real = facts(2, a2s_players=60, steam_players=0, inflated_24h=12, list_confirmed_24h=1)
    s, reasons = analysis.score(real, ctx([real]))
    assert s == 100 and [r["code"] for r in reasons] == ["list_confirms_players"]


def test_silent_server_with_players_is_not_punished_twice():
    kw = dict(max_players=400, answered_24h=0, checks_24h=12, answered_7d=0, checks_7d=80, days_7d=7, last_answered=None, a2s_players=None)
    busy, quiet = (facts(n, steam_players=n, peak_24h=n, **kw) for n in (300, 2))
    c = ctx([busy, quiet])
    assert analysis.score(busy, c)[0] == 60 and [r["code"] for r in analysis.score(busy, c)[1]] == ["not_answering"]
    assert analysis.score(quiet, c)[0] == 35


def test_rust_counts_that_are_close_cost_nothing(monkeypatch):
    kw = dict(max_players=200, inflated_24h=12, checks_24h=12, answered_24h=12)
    atlas = facts(1, a2s_players=209, steam_players=175, own_sum_24h=2400, steam_sum_24h=1900, **kw)
    werewolf = facts(2, a2s_players=233, steam_players=22, own_sum_24h=2600, steam_sum_24h=300, **kw)
    c = ctx([atlas, werewolf])
    assert analysis.score(atlas, c)[0] == 35                  # other games: unchanged
    monkeypatch.setattr(analysis.config, "IS_RUST", True)
    assert analysis.score(atlas, c)[0] == 100
    assert analysis.score(werewolf, c)[0] == 35
