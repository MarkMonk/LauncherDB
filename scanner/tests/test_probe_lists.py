from launcherdb import a2s, probe_lists


def P(name, dur):
    return a2s.Player(name, 0, dur)


def test_compare_spots_shared_names_and_frozen_times():
    servers = [(1, "1.1.1.1", 2302, 10), (2, "1.1.1.1", 2402, 5)]
    # the same 3 names on both servers at once, times not moving between rounds
    fake1 = {1: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)]),
             2: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)])}
    fake2 = {1: (100, [P("Ivan", 610), P("Petr", 1100), P("Oleg", 30)]),
             2: (100, [P("Ivan", 600), P("Petr", 1200), P("Oleg", 30)])}
    r = probe_lists.compare(servers, fake1, fake2, 90)
    assert r["names_shared_across_servers"] == [1.0, 1.0] and r["time_grew_by_gap"] == 0.0
    assert r["claimed"] == 200 and r["steam"] == 15 and r["time_went_back"] > 0
    real1 = {1: (3, [P("a", 600), P("b", 60), P("c", 3000)]), 2: (2, [P("d", 100), P("e", 50)])}
    real2 = {1: (3, [P("a", 690), P("b", 150), P("c", 3090)]), 2: (2, [P("d", 190), P("f", 5)])}
    r = probe_lists.compare(servers, real1, real2, 90)
    assert r["names_shared_across_servers"] == [0.0, 0.0] and r["time_grew_by_gap"] == 1.0
    assert r["turnover_in_gap"] == 0.25 and r["median_time_change_s"] == 90


def test_blank_names_are_compared_by_time():
    t = [600.0, 60.0, 3000.0]
    assert probe_lists.times_matching(t, [x + 90 for x in t] + [5.0], 90) == 3
    assert probe_lists.times_matching(t, t, 90) == 0 and probe_lists.times_matching(t, t, 0) == 3
    r = probe_lists.compare([(1, "1.1.1.1", 1, 3)], {1: (3, [P("", x) for x in t])},
                            {1: (3, [P("", x + 90) for x in t])}, 90)
    assert r["any_time_advanced"] == 1.0 and r["any_time_frozen"] == 0.0 and r["named"] == 0
