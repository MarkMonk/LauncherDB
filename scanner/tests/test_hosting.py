import pytest

from launcherdb import hosting


def test_provider_for_prefers_reverse_dns_over_network():
    # a game host renting space in a datacentre: its own hostname wins
    assert hosting.provider_for("srv12.gtxgaming.co.uk", "ovh.net", "OVH SAS") == ("GTXGaming", "game_host")
    assert hosting.provider_for(None, "ovh.net", "OVH SAS") == ("OVHcloud", "datacentre")
    assert hosting.provider_for("static.1.2.3.4.clients.your-server.de", "hetzner.com", "Hetzner Online GmbH") \
        == ("Hetzner", "datacentre")
    assert hosting.provider_for("ms1234.nitrado.net", None, None) == ("Nitrado", "game_host")
    assert hosting.provider_for(None, None, "Some Small ISP") == (None, None)
    assert hosting.provider_for(None, None, None) == (None, None)
