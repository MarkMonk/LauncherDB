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


def test_names_found_in_registry_blocks():
    pf = hosting.provider_for
    # (ptr, as_domain, as_name, block_org, block_netname, block_descr)
    assert pf(None, "kairos.example", "Kairos Ltd.", None, "RU-KAIROS-20200429", None) == ("Kairos", "datacentre")
    assert pf("static.1.clients.your-server.de", "hetzner.com", "Hetzner Online GmbH", None,
              "NUCORE-INTERNET-SERVICES-GMBH", None) == ("NUCORE", "datacentre")      # block beats Hetzner
    assert pf(None, None, "Infraly, LLC", "VYKIX.COM / RACKFPS.COM / LIMITBRAVITY - LDA", "LIMITBRAVITYLDA", None) \
        == ("VYKIX / RackFPS", "game_host")
    assert pf(None, None, "LIMITBRAVITY - LDA", None, None, None) == ("VYKIX / RackFPS", "game_host")
    assert pf(None, None, "IHOR HOSTING LTD", None, "PSERVERS-CLOUD-HOSTING", None) == ("PSERVERS", "game_host")
    assert pf(None, None, "ZONENETWORKS.COM.AU", "Dedicated Gaming Pty Ltd", "DEDIGAME-AU", None) \
        == ("Dedicated Gaming", "game_host")
    assert pf(None, None, "Core4Net, s.r.o.", None, "FAKAHEDA", None) == ("Fakaheda", "game_host")
    assert pf(None, None, "PebbleHost Ltd", None, "UK-PEBBLEHOST-20170602", None) == ("PebbleHost", "game_host")
    assert pf(None, None, "ITP-Solutions", "DeinServerHost", "DE-DeinServerHost", None) == ("DeinServerHost", "game_host")
    assert pf(None, None, "YORKHOST SAS", None, "Unesty", None) == ("Unesty", "datacentre")
    assert pf(None, None, "Suvorov", None, "ARKCORE", None) == ("ARKCORE", "datacentre")


def test_names_with_spaces_match():
    assert hosting.provider_for(None, None, "Serverside.com", "Host Havoc", "SERVERSIDE-DALLAS", None) \
        == ("Host Havoc", "game_host")
    assert hosting.provider_for(None, None, "Survival Servers LLC", None, None, None)[0] == "Survival Servers"
    assert hosting.provider_for("x.hosthavoc.com", None, None)[0] == "Host Havoc"
