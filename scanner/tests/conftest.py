import pytest


@pytest.fixture(autouse=True)
def _no_live_steam_total(monkeypatch):
    """Scans ask Steam for the game's total player count; tests never reach the internet."""
    from launcherdb import steam

    async def none(client):
        return None

    monkeypatch.setattr(steam, "get_current_players", none)

    from launcherdb import dzsa

    async def no_dzsa(client, ip, port):
        return None

    monkeypatch.setattr(dzsa, "get_mods", no_dzsa)


@pytest.fixture(autouse=True)
def _no_live_rules(monkeypatch, request):
    """Tests that want A2S_RULES answers patch query_rules themselves (the parser tests talk
    to a local UDP server and keep the real one)."""
    from launcherdb import a2s
    if request.module.__name__.endswith("test_parsers"):
        return

    async def none(host, port, timeout=2.5):
        raise a2s.A2SError("no rules in tests")

    monkeypatch.setattr(a2s, "query_rules", none)
