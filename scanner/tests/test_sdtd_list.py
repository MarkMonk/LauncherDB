"""The same real list entries and values as GameHub's tests (packages/games/test/sevendays.test.ts)."""
from launcherdb.sdtd_list import parse

VORTEX = "PAIDAAwAALKvsAMSA6QBB4ACAzQeAgAAIKQBAAADAgQAiwGkAaQBpAEHAAFBAJSkAxIYKoCAAQcFMhSTHA=="
PASSWORD_PVP = "PAADAAgAAre9pAISA6QBB4ABBSkHAAQEHqgPAgEDAwQEpAGWAqQBpAEHAAEtAJSkAw8FFIBgDgSWAjzTEQ=="
HALF_LOOT = "uAEBAAAgAACHvdgBFAMyB4gDAymnDwIAABQyAAADAwQBpAGkAaQBpAEHAAEtAL7zBAYKEIBwQQgyFNMV"
V26 = "A7gBAQMAEAAAq7WpARIApAEegAEFKQcABAQypAEAAAICAwCkAaQBpAGkAQoACC0AmqUDGwMegIABQQgypAGTEQ=="


def has(row, **want):
    return {k: row[k] for k in want} == want


def test_world_settings():
    assert parse(VORTEX, 26900, 42) == {
        "day": 148, "hour": 14, "killingMode": 0, "bloodMoonEvery": 7, "xp": 75, "loot": 100, "dayLength": 60,
        "worldSize": 8192, "landClaims": 3, "maxZombies": 128, "eac": True, "password": False}
    assert has(parse(PASSWORD_PVP, 26900, 20), killingMode=2, eac=False, password=True)
    assert has(parse(HALF_LOOT, 40190, 16), killingMode=0, loot=50, eac=True, password=True)
    assert has(parse(V26, 26970, 30), day=58, killingMode=0, bloodMoonEvery=10, xp=100, dayLength=120,
               eac=False, password=True)


def test_rows_that_do_not_line_up():
    assert parse(VORTEX, 26901, 42) is None and parse(VORTEX, None, 42) is None
    assert parse("not base64!", 26900, 42) is None and parse("", 26900, 42) is None and parse("A", 1, 1) is None
