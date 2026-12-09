from launcherdb import hosting, rdap

RIPE_LIKE = {
    "handle": "185.125.216.0 - 185.125.216.255", "startAddress": "185.125.216.0",
    "endAddress": "185.125.216.255", "name": "GAMEHOST-NET", "type": "ASSIGNED PA", "country": "RU",
    "parentHandle": "185.125.216.0 - 185.125.219.255",
    "cidr0_cidrs": [{"v4prefix": "185.125.216.0", "length": 24}],
    "remarks": [{"title": "description", "description": ["Game servers", "Moscow"]}],
    "entities": [
        {"handle": "ORG-GH1-RIPE", "roles": ["registrant"],
         "vcardArray": ["vcard", [["version", {}, "text", "4.0"], ["fn", {}, "text", "GameHost LLC"]]]},
        {"handle": "ABUSE-1", "roles": ["abuse"],
         "vcardArray": ["vcard", [["fn", {}, "text", "Abuse desk"]]]},
    ],
}
ARIN_LIKE = {
    "handle": "NET-64-188-98-0-1", "startAddress": "64.188.98.0", "endAddress": "64.188.99.255",
    "name": "CUST-BLOCK", "entities": [
        {"roles": ["technical"], "vcardArray": ["vcard", [["fn", {}, "text", "Some NOC"]]],
         "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "Dusk Gaming Inc"]]]}]}],
}


def test_parse_ripe_and_arin_styles():
    b = rdap.parse(RIPE_LIKE, "https://rdap.db.ripe.net/")
    assert b["org_name"] == "GameHost LLC" and b["netname"] == "GAMEHOST-NET"
    assert b["cidr"] == "185.125.216.0/24" and b["descr"] == "Game servers | Moscow" and b["country"] == "RU"
    a = rdap.parse(ARIN_LIKE, "https://rdap.arin.net/registry/")
    assert a["org_name"] == "Dusk Gaming Inc"                 # nested registrant found
    assert a["cidr"] == "64.188.98.0/23"                      # worked out from the range
    assert rdap.parse({"handle": "x"}, "r") is None


def test_bootstrap_picks_registry():
    table = rdap.bootstrap_table({"services": [
        [["185.0.0.0/8"], ["https://rdap.db.ripe.net/"]],
        [["64.0.0.0/8"], ["http://rdap.arin.net/registry/", "https://rdap.arin.net/registry/"]],
    ]})
    assert rdap.base_for("185.125.216.184", table) == "https://rdap.db.ripe.net/"
    assert rdap.base_for("64.188.98.203", table) == "https://rdap.arin.net/registry/"   # https preferred
    assert rdap.base_for("10.0.0.1", table) is None


def test_block_holder_names_a_reseller_inside_a_datacentre():
    # network owner says OVH, but the registered block belongs to a game host
    assert hosting.provider_for(None, "ovh.net", "OVH SAS", "Pingperfect Ltd", "PP-GAMES", None) \
        == ("Pingperfect", "game_host")
    assert hosting.provider_for(None, "ovh.net", "OVH SAS", "Some Unknown Ltd", None, None) \
        == ("OVHcloud", "datacentre")


def test_maintainer_handles_are_not_used_as_holder_names():
    for h in ("MNT-NETART", "IP-RIPE", "HOS-GUN", "netutils-mnt", "POWER-SERVERS-ROLE-ORG", "lir-uk-pebblehost-1-MNT"):
        assert rdap.looks_like_handle(h), h
    for n in ("GameHost LLC", "Dedicated Gaming Pty Ltd", "OVH GmbH", "DeinServerHost", "Rage4 Networks Limited"):
        assert not rdap.looks_like_handle(n), n
    obj = dict(RIPE_LIKE, entities=[{"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "MNT-NETART"]]]}],
               name="ARKCORE")
    b = rdap.parse(obj, "r")
    assert b["org_name"] is None and b["netname"] == "ARKCORE"
