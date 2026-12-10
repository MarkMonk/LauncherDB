import pytest


@pytest.fixture(autouse=True)
def _no_live_steam_total(monkeypatch):
    """Scans ask Steam for the game's total player count; tests never reach the internet."""
    from launcherdb import steam

    async def none(client):
        return None

    monkeypatch.setattr(steam, "get_current_players", none)
