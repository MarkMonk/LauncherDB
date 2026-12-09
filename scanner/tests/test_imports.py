import datetime as dt

from launcherdb import battlemetrics, workshop_history

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.timezone.utc)

PAGE = """
<div class="workshopAnnouncement changeLogCtn"><div class="headline">Update: 13 Oct @ 6:26am </div>
<p id="1760336793">Release 1.5.9<br>- Added: DayZ 1.30 compatibility</p></div>
<div class="workshopAnnouncement changeLogCtn"><div class="headline">Update: 19 Feb @ 8:38am </div>
<p id="1739954280">Release 1.5.8</p></div>
<div class="workshop_paging_summary">Showing 1-10 of 46 entries</div>
"""


def test_changelog_ids_and_total():
    times, total = workshop_history.parse_page(PAGE, NOW)
    assert total == 46
    assert times[0] == dt.datetime.fromtimestamp(1760336793, dt.timezone.utc)
    assert len(times) == 2


def test_changelog_headlines_when_no_ids():
    html = """<div class="headline">Update: 13 Oct @ 6:26am </div>
              <div class="headline">Update: 13 Jul, 2022 @ 11:05pm </div>
              <div class="headline">Update: Dec 20 @ 1:00pm </div>
              Showing 1-3 of 3 entries"""
    times, total = workshop_history.parse_page(html, NOW)
    assert total == 3
    assert times == [dt.datetime(2026, 10, 13, 6, 26, tzinfo=dt.timezone.utc),
                     dt.datetime(2022, 7, 13, 23, 5, tzinfo=dt.timezone.utc),
                     dt.datetime(2025, 12, 20, 13, 0, tzinfo=dt.timezone.utc)]   # no year, in the future: last year


def test_bm_points_both_shapes():
    payload = {"data": [
        {"type": "dataPoint", "attributes": {"timestamp": "2026-12-01T00:00:00.000Z", "value": 41.5,
                                             "min": 10, "max": 60}},
        ["2026-12-02T00:00:00Z", 30],
        {"type": "dataPoint", "attributes": {}},
    ]}
    pts = battlemetrics.parse_points(payload)
    assert pts[0] == (dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), 41.5, 10, 60)
    assert pts[1][1] == 30 and len(pts) == 2
