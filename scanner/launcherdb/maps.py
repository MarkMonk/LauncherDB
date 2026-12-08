"""Turn the raw map value servers report into one display name per map.

Servers report the terrain's internal name (`chernarusplus`, `enoch`) and many use
variants (`chernarusplusgloom`, `namalsk_winter`). Stats group by the display name.
The raw value is kept too.
"""
from __future__ import annotations

import re

# Exact raw value (lower-case) -> display name.
MAP_NAMES = {
    "chernarusplus": "Chernarus", "chernarus": "Chernarus", "chernarus+": "Chernarus",
    "chernarusplusgloom": "Chernarus", "chernarusgloom": "Chernarus", "chernarusgloomy": "Chernarus",
    "chernarus2": "Chernarus 2", "chernarus 2": "Chernarus 2",
    "chernarus2035": "Chernarus 2035", "chernarus_2035": "Chernarus 2035",
    "enoch": "Livonia", "enochgloom": "Livonia", "livonia": "Livonia",
    "sakhal": "Sakhal",
    "namalsk": "Namalsk", "namalsk_winter": "Namalsk", "namalskwinter": "Namalsk",
    "deerisle": "Deer Isle", "deer isle": "Deer Isle",
    "nasdara": "Nasdara",
    "banov": "Banov", "banovfrost": "Banov Frost",
    "esseker": "Esseker",
    "takistanplus": "Takistan", "takistan": "Takistan",
    "pnw": "PNW",
    "alteria": "Alteria",
    "rostow": "Rostow", "rostov": "Rostow",
    "melkart": "Melkart",
    "nhchernobyl": "NH Chernobyl",
    "pripyat": "Pripyat",
    "exclusionzone": "Exclusion Zone", "exclusion zone": "Exclusion Zone",
    "exclusionzoneplus": "Exclusion Zone Plus",
    "iztek": "Iztek", "valning": "Valning", "chiemsee": "Chiemsee",
    "korn": "Kørn", "kørn": "Kørn",
    "dlmalden": "Malden", "napf": "Napf", "alternapf": "Alternapf",
    "taviana": "Taviana", "origins": "Origins", "laidlawisland": "Laidlaw Island",
    "deadcity": "Dead City", "flatwoods": "Flatwoods", "greencounty": "Green County",
    "greenfallisland": "Greenfall Island", "greenfall_island": "Greenfall Island",
    "heavenshollow": "Heavens Hollow", "iceshaft": "Ice Shaft", "mecklenburg": "Mecklenburg",
    "medievaldayz": "Medieval DayZ", "medieval_dayz": "Medieval DayZ",
    "muntsarrat": "Muntsarrat", "newfrontier": "New Frontier",
    "swansisland": "Swans Island", "swans island": "Swans Island",
    "yiprit": "Yiprit", "vela": "Vela", "fogfall": "Fogfall", "fodland": "Fodland",
    "frostkod": "Frostkod",
}

# Prefix fallbacks for variants not listed above, longest first.
_PREFIXES = sorted(
    [("chernarusplus", "Chernarus"), ("enoch", "Livonia"), ("namalsk", "Namalsk"),
     ("deerisle", "Deer Isle"), ("sakhal", "Sakhal"), ("takistan", "Takistan"),
     ("exclusionzone", "Exclusion Zone"), ("banov", "Banov")],
    key=lambda p: -len(p[0]),
)

# Words in a server name that identify the map, used only when the server reports none.
_NAME_HINTS = [
    ("Chernarus", r"chernarus|cherno"), ("Livonia", r"livonia|enoch"), ("Namalsk", r"namalsk"),
    ("Sakhal", r"sakhal"), ("Deer Isle", r"deer ?isle"), ("Nasdara", r"nasdara"),
    ("Banov", r"banov"), ("Esseker", r"esseker"), ("Takistan", r"takistan"),
    ("Alteria", r"alteria"), ("Rostow", r"rostow|rostov"), ("Pripyat", r"pripyat"),
]
_NAME_RES = [(m, re.compile(rf"\b(?:{p})\b", re.I)) for m, p in _NAME_HINTS]


def _title(raw: str) -> str:
    return " ".join(w[:1].upper() + w[1:] for w in re.split(r"[_\s]+", raw.strip()) if w)


def display_name(raw_map: str | None, server_name: str | None = None) -> str | None:
    """Display name for a raw map value; falls back to the server name when the map is empty."""
    raw = (raw_map or "").strip().lower()
    if raw:
        if raw in MAP_NAMES:
            return MAP_NAMES[raw]
        for prefix, name in _PREFIXES:
            if raw.startswith(prefix):
                return name
        return _title(raw)
    if server_name:
        for name, rx in _NAME_RES:
            if rx.search(server_name):
                return name
    return None
