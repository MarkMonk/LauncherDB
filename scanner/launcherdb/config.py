"""Settings, all read from environment variables."""
import os


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


STEAM_API_KEY = os.environ.get("STEAM_API_KEY", "")
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://launcherdb:launcherdb@postgres:5432/launcherdb"
)

DAYZ_APP_ID = 221100

# Which game this scanner instance collects. Each game keeps its own copy of every table in
# its own database schema (DayZ: public, the original), so one game's figures can never mix
# into another's; the website/API reads across them by schema.
GAMES = {
    "dayz": {"name": "DayZ", "app_id": 221100, "schema": "public", "battlemetrics": "dayz"},
    "rust": {"name": "Rust", "app_id": 252490, "schema": "rust", "battlemetrics": "rust"},
    "7dtd": {"name": "7 Days to Die", "app_id": 251570, "schema": "sdtd", "battlemetrics": "7dtd"},
    "scum": {"name": "SCUM", "app_id": 513710, "schema": "scum", "battlemetrics": "scum"},
    "pz": {"name": "Project Zomboid", "app_id": 108600, "schema": "pz", "battlemetrics": "zomboid"},
    "asa": {"name": "ARK: Survival Ascended", "app_id": 2399830, "schema": "asa", "battlemetrics": "arksa"},
}
GAME = os.environ.get("GAME", "dayz").strip().lower()
if GAME not in GAMES:
    raise SystemExit(f"GAME must be one of {', '.join(GAMES)}, not {GAME!r}")
APP_ID = GAMES[GAME]["app_id"]
DB_SCHEMA = GAMES[GAME]["schema"]
BM_GAME = GAMES[GAME]["battlemetrics"]
IS_DAYZ = GAME == "dayz"   # Workshop mods, DZSA, A2S_RULES mod lists, DayZ tags and maps
IS_RUST = GAME == "rust"   # keyword tags, uncapped player counts from cp/mp
IS_SDTD = GAME == "7dtd"   # server settings from A2S_RULES (see sdtd.py)
IS_SCUM = GAME == "scum"   # official servers by name, tags from names, A2S_RULES kept (see scum.py)
IS_PZ = GAME == "pz"       # public dedicated servers only; tags from keywords, settings from A2S_RULES (pz.py)
IS_ASA = GAME == "asa"     # Wildcard's official + Nitrado lists, no Steam list or A2S (asa.py)
LIST_ONLY = IS_SCUM or IS_ASA   # everything comes with the game's own list: nothing to query
WANTS_SETTINGS = IS_SDTD or IS_SCUM or IS_PZ or IS_ASA   # servers.settings: A2S_RULES (7DTD), the master record (SCUM)
# SCUM's own server list (see scum_master.py): proxies tried in order, host:port.
SCUM_MASTER_SERVERS = [x.strip() for x in os.environ.get(
    "SCUM_MASTER_SERVERS",
    "proxy-1.scum.masterserver.info:405,proxy-2.scum.masterserver.info:405,proxy-3.scum.masterserver.info:405",
).split(",") if x.strip()]
SCUM_MASTER_TIMEOUT = _float("SCUM_MASTER_TIMEOUT", 10)
# A player list of this many entries or more is "full": A2S can't carry many more (about 250),
# so it neither confirms nor disproves a bigger claim.
PLAYER_LIST_FULL = _int("PLAYER_LIST_FULL", 240)
# DayZ's fake lists show everyone joined at once or never connected. Rust servers (Rustoria,
# Rusticated) report join times differently, so the timing test is DayZ-only.
LIST_TIMING_CHECKS = os.environ.get("LIST_TIMING_CHECKS", "1" if IS_DAYZ else "0").strip() not in ("0", "false", "no", "")
# Backup folder, mounted read-only, so the status report can show the newest dumps (optional).
BACKUP_DIR = os.environ.get("BACKUP_DIR", "/backups")
# Status report in the log: after every check and import, plus every N minutes (0 = off).
# Both scanners share the log reader's ~1 MB window, so the timed report is off by default.
STATUS_EVERY_MIN = _int("STATUS_EVERY_MIN", 0)

# Query pacing: new servers started per second, and how many may be in flight.
QUERY_RATE = _float("QUERY_RATE", 25)
QUERY_CONCURRENCY = _int("QUERY_CONCURRENCY", 300)
QUERY_TIMEOUT = _float("QUERY_TIMEOUT", 2.5)
QUERY_RETRIES = _int("QUERY_RETRIES", 1)

# Steam server list page size (one request returns at most this many servers).
STEAM_LIST_LIMIT = _int("STEAM_LIST_LIMIT", 10000)
# Most server list requests one scan may make while splitting capped requests.
STEAM_LIST_MAX_REQUESTS = _int("STEAM_LIST_MAX_REQUESTS", 400)

# Use the DZSA launcher API when a server's A2S_RULES mod list can't be decoded.
DZSA_ENABLED = os.environ.get("DZSA_ENABLED", "1") == "1"
DZSA_RATE = _float("DZSA_RATE", 5)  # requests per second

# Re-fetch Workshop details for a mod at most this often.
WORKSHOP_REFRESH_HOURS = _int("WORKSHOP_REFRESH_HOURS", 20)
# Mods on servers with players: Workshop details at most this old (refreshed at light checks).
LIGHT_MOD_LISTS = os.environ.get("LIGHT_MOD_LISTS", "1") == "1"   # DayZ: mod lists at every light check
WORKSHOP_BUSY_REFRESH_HOURS = _float("WORKSHOP_BUSY_REFRESH_HOURS", 1.75)

# Start-up history imports, spaced per game so that after a deploy the scanners don't all query
# BattleMetrics at once (its rate limit made requests fail). Minutes after start-up.
_STARTUP_IMPORT_MIN = {"dayz": 2, "rust": 7, "7dtd": 12, "scum": 17, "pz": 22, "asa": 27}
STARTUP_IMPORTS_DELAY_MIN = float(os.environ.get("STARTUP_IMPORTS_DELAY_MIN", _STARTUP_IMPORT_MIN.get(GAME, 2)))

# Schedules (cron syntax, UTC).
FULL_SCAN_CRON = os.environ.get("FULL_SCAN_CRON", "7 4 * * *")
LIGHT_CHECK_CRON = os.environ.get("LIGHT_CHECK_CRON", "37 */2 * * *")
# More light checks between the scheduled ones, for games where a check is quick (cron lines
# separated by ";", empty = none). SCUM's check is one master-list download and takes about 20
# seconds: with its :22 (odd hours) checks and the 08:52 full scan these make one every 30 minutes.
# ARK (one download, about 50 seconds) and Project Zomboid (under 2 minutes) the same since 23 Dec.
_EXTRA_CHECKS = {
    "scum": "22 */2 * * *; 52 0-7,9-23 * * *",
    "asa": "22 * * * *; 52 1-23/2 * * *",
    "pz": "22 * * * *; 52 */2 * * *",
}
# Quick checks (quick.py): only servers that had players in the last day, for games whose regular
# check is slow. Not at 04:07, when DayZ's full scan starts.
_QUICK_CHECKS = {"dayz": "7 0-3,5-23 * * *; 37 1-23/2 * * *", "rust": "37 * * * *; 7 */2 * * *",
                 "7dtd": "7 * * * *; 37 */2 * * *"}
# Between those, busy checks: the same, but only servers showing players at the last check, so their
# counts are at most about 10 minutes old. A regular check that finds another check running is skipped
# altogether, so none may start just before one (tested) or while a long one normally still runs.
_BUSY_CHECKS = {"dayz": "17,27 0-3,5-23 * * *; 47 1-23/2 * * *; 57 * * * *",
                "rust": "17,27,57 * * * *; 47 0-4,6-23 * * *",
                "7dtd": "17,27 0-6,8-23 * * *; 47,57 * * * *"}
QUICK_CHECK_CRON = os.environ.get("QUICK_CHECK_CRON", _QUICK_CHECKS.get(GAME, ""))
BUSY_CHECK_CRON = os.environ.get("BUSY_CHECK_CRON", _BUSY_CHECKS.get(GAME, ""))
EXTRA_CHECKS_CRON = os.environ.get("EXTRA_CHECKS_CRON", _EXTRA_CHECKS.get(GAME, ""))
RUN_FULL_SCAN_ON_START = os.environ.get("RUN_FULL_SCAN_ON_START", "1") == "1"

# Servers whose names use these scripts are left out (counted, not stored). Comma list of
# han (Chinese characters), kana (Japanese), hangul (Korean); empty keeps everything.
EXCLUDE_NAME_SCRIPTS = {x.strip() for x in os.environ.get("EXCLUDE_NAME_SCRIPTS", "han").split(",") if x.strip()}

# Hosting lookup (IPinfo Lite + reverse DNS). Empty token = skipped.
IPINFO_TOKEN = os.environ.get("IPINFO_TOKEN", "").strip()
IPINFO_REFRESH_DAYS = _int("IPINFO_REFRESH_DAYS", 30)
IPINFO_CONCURRENCY = _int("IPINFO_CONCURRENCY", 10)
IPINFO_MAX_PER_RUN = _int("IPINFO_MAX_PER_RUN", 20000)
PTR_TIMEOUT = _float("PTR_TIMEOUT", 3.0)

# Registered address blocks via RDAP (see rdap.py).
RDAP_ENABLED = os.environ.get("RDAP_ENABLED", "1").strip() not in ("0", "false", "no", "")
RDAP_CONCURRENCY = _int("RDAP_CONCURRENCY", 3)
RDAP_MAX_PER_RUN = _int("RDAP_MAX_PER_RUN", 1500)
RDAP_REFRESH_DAYS = _int("RDAP_REFRESH_DAYS", 60)
RDAP_DELAY = _float("RDAP_DELAY", 0.3)

# Network-level fake detection (see networks.py).
NETWORK_MIN_SERVERS = _int("NETWORK_MIN_SERVERS", 100)
NETWORK_MAX_ACTIVE_SHARE = _float("NETWORK_MAX_ACTIVE_SHARE", 0.01)
NETWORK_MIN_CHECKS = _int("NETWORK_MIN_CHECKS", 6)
NETWORK_ALLOWLIST = {int(x) for x in os.environ.get("NETWORK_ALLOWLIST", "").replace("AS", "").split(",")
                     if x.strip().isdigit()}

# Server farms: IPs with at least this many listings, nearly all empty.
FARM_MIN_LISTINGS = _int("FARM_MIN_LISTINGS", 50)
FARM_EMPTY_SHARE = _float("FARM_EMPTY_SHARE", 0.95)
FARM_SAMPLE = _int("FARM_SAMPLE", 3)                  # listings queried directly per farm IP

# Phase 2 trust score thresholds.
INFLATION_MARGIN = _int("INFLATION_MARGIN", 5)        # Steam may exceed the server's own count by
INFLATION_RATIO = _float("INFLATION_RATIO", 0.2)      # max(margin, ratio * own count) before it counts
PLAYER_LIST_MATCH = _float("PLAYER_LIST_MATCH", 0.7)  # share of the claimed count the player list must name
LIST_NAMED_FAKE = _float("LIST_NAMED_FAKE", 0.9)     # DayZ: named share of a list that Steam doesn't back = fake
STEAM_SHARE_FAKE = _float("STEAM_SHARE_FAKE", 0.3)   # ... "doesn't back": Steam under this share of the claim
IP_CROWD = _int("IP_CROWD", 25)                       # empty servers on an IP with this many listings
IP_CROWD_HIGH = _int("IP_CROWD_HIGH", 100)
TRUST_MIN_HISTORY_DAYS = _int("TRUST_MIN_HISTORY_DAYS", 3)  # days of data before uptime counts

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# History imports (see battlemetrics.py, workshop_history.py), daily plus once after start-up.
IMPORTS_CRON = os.environ.get("IMPORTS_CRON", "23 */4 * * *")
BM_ENABLED = os.environ.get("BM_ENABLED", "1").strip() not in ("0", "false", "no", "")
BM_TOKEN = os.environ.get("BM_TOKEN", "").strip()          # optional: higher rate limit
BM_PER_MINUTE = _int("BM_PER_MINUTE", 250 if BM_TOKEN else 50)
BM_MIN_TRUST = _int("BM_MIN_TRUST", 80)                     # only servers our own checks trust
# ARK: thousands of community servers have a player or two, and each import is ~500 history
# points per server (1.5 GB in ARK's first day), so ARK imports only servers that reached 10+
# players in the last 3 days, at most 300 per run.
BM_MAX_SERVERS = _int("BM_MAX_SERVERS", 300 if IS_ASA else 4000)   # per run, busiest first
BM_MIN_PEAK = _int("BM_MIN_PEAK", 10 if IS_ASA else 1)             # players reached in the last 3 days
BM_LIST_PAGES = _int("BM_LIST_PAGES", 80)                   # DayZ list pages (100 each) to match IDs
BM_SEARCH_UNMATCHED = os.environ.get("BM_SEARCH_UNMATCHED", "1").strip() not in ("0", "false", "no", "")
# Workshop change-note pages: Steam has refused them (HTTP 429) from the VPS for days and the
# crawl sits in back-off for hours, so it is off unless switched on. Mod update dates still
# come from the daily Workshop details check.
CHANGELOG_ENABLED = os.environ.get("CHANGELOG_ENABLED", "0").strip() not in ("0", "false", "no", "")
CHANGELOG_TOP_MODS = _int("CHANGELOG_TOP_MODS", 300)
CHANGELOG_MAX_PAGES = _int("CHANGELOG_MAX_PAGES", 30)       # 10 entries a page
CHANGELOG_DELAY = _float("CHANGELOG_DELAY", 30)             # seconds between page requests (doubles on refusal)
CHANGELOG_PAGES_PER_RUN = _int("CHANGELOG_PAGES_PER_RUN", 150)
