# LauncherDB

A free daily database of game servers (DayZ and its mods; Rust, 7 Days to Die and SCUM since 10 Dec 2026),
with fake and duplicate servers filtered out.

Phases 1 and 2 are built: the scanner, the database, duplicate detection and the trust score.
Phase 3 has started: the API is live (below); the public stats website comes next.

## What runs

| Service | What it does |
| --- | --- |
| `postgres` | PostgreSQL 17. No public port: only reachable inside the Docker network. |
| `scanner` | DayZ: full scan once a day (04:07 UTC) and a light player-count check every 2 hours (:37, even hours). Also runs a full scan on first start. |
| `scanner-rust` | Rust: the same scanner with `GAME=rust`. Full scan 05:47 UTC, light checks at :07 on odd hours, so it never overlaps DayZ. |
| `scanner-7dtd` | 7 Days to Die: `GAME=7dtd`, schema `sdtd`. Full scan 07:17 UTC, light checks at :37 on odd hours. |
| `scanner-scum` | SCUM: `GAME=scum`, schema `scum`. Full scan 08:52 UTC, light checks at :22 on odd hours. |
| `api` | The API (below), every game. No public port: it is reached only through `cloudflared` at `https://api.gamehubdb.io`. |
| `cloudflared` | Cloudflare Tunnel: `https://api.gamehubdb.io` reaches the `api` service through an outgoing connection to Cloudflare (public hostname `api.gamehubdb.io` → `http://api:8080`, set in Cloudflare Zero Trust). Needs `CLOUDFLARE_TUNNEL_TOKEN`. |
| `backup` | Compressed `pg_dump` (`launcherdb-YYYY-MM-DD-HHMM.sql.gz`) every day at 03:30 UTC (and at start-up if none is under a day old) into `/var/backups/dayz` on the host, checked with `gzip -t`, kept 14 days. With `OFFSITE_*` set, each dump is also copied to an S3-compatible bucket (Cloudflare R2 by default) and kept there 30 days. Results go to `last-backup.txt` / `offsite-last.txt`, which the status report shows. |

### Games

Logging is sized for the Hostinger log reader, which returns only about 300 lines across all
services: after every check and import (and at start-up) each scanner logs a one-line
`LAUNCHERDB_SUMMARY_<GAME>` (totals, latest check, last runs, database and table sizes, newest
backups); the full report (`LAUNCHERDB_STATUS`, `LAUNCHERDB_STATUS_<GAME>`, 50-130 KB) only
after the daily full scan. `STATUS_EVERY_MIN` adds a timed full report. Redeploying recreates
the containers and clears their logs, so save the logs first.

Workshop change-note pages (`workshop_history.py`) are off by default (`CHANGELOG_ENABLED=1`
turns them on): Steam refuses them from the VPS (HTTP 429). Mod update dates still come from
the daily Workshop details check. Stored names are re-read only when `names.PARSER_VERSION`
changes (kept in the `meta` table).

One scanner process per game (`GAME=dayz`, the default, `GAME=rust`, `GAME=7dtd` or `GAME=scum`). Each game
has its own copy of every table in its own PostgreSQL schema: DayZ in `public` (where it always
was), Rust in `rust`, 7 Days to Die in `sdtd` (a schema name can't start with a digit), SCUM in `scum`. The connection's `search_path` picks the schema, so the same code serves every game
and one game's figures can never mix into another's; the website/API reads a game by its
schema. The nightly backup dumps the whole database, both games included.

What differs for Rust:
- **No mods.** Rust servers have no Workshop mods (plugins aren't visible from outside), so
  `A2S_RULES` mod lists, DZSA, Workshop details and change notes are DayZ-only. A Rust server's
  Oxide / Carbon / modded tags are kept instead.
- **Tags** (`rust_tags.py`): max / current players and queue (`mp`, `cp`, `qp`), the **last wipe
  time** (`born`, stored exactly in `servers.wiped_at` and in `server_wipes` with source `born`),
  game mode (`gm`), system checks (`sc`, stored as `secure` when TPM and Secure Boot are required
  of every player), protocol and build, browser tags written out (wipe schedule, difficulty, PvE,
  modded, Oxide/Carbon, also from the compressed `^w^v...` form), and region. Stored in
  `servers.tags` as e.g. `weekly, vanilla, oxide, modded, EU, gm:vanilla`.
- **Server details** (`rust_details.py`, from A2S_RULES; tested 25 Dec 2026, 97% of servers answer):
  description, website, Discord, images, map page, world size and seed in `rust_details`, rewritten
  only when they change; frame rate, objects, memory and uptime in `rust_performance`, one row per
  server per day. Read for servers with players at every regular check and for all at the full scan.
  Owners cap the frame rate, so compare a server with its own usual figure, never with another's.
  `GET /v1/rust/servers/{id}` gives them as `details`; performance is owner only. Log:
  `LAUNCHERDB_RUSTDETAILS`.
- **Official servers** have no tag of their own, so they are recognised by Facepunch's naming
  (a name starting "Facepunch ...").
- **Steam list splits**: no map split (most servers run "Procedural Map"); players, password,
  VAC, region (EU / NA), transport, status, OS and dedicated instead.
- The version check (`outdated_version`) is DayZ-only: Rust versions aren't `major.minor`.
- **Player counts over ~250.** Rust answers `A2S_INFO` with players and max players capped at
  about 250 (one byte), and its player list stops at about 250 entries too. The keywords carry
  the real figures (`cp`, `mp`), so they are used when higher (BattleMetrics showed servers
  averaging 1,000+ players that A2S reported as 253). A list of `PLAYER_LIST_FULL` (240) or more
  entries can't settle a bigger claim, so it gives no verdict. Rust checks before 10 Dec 2026
  15:40 UTC under-count the biggest servers.
- **Join-time test off.** DayZ's fake player lists show everyone joined at once or never
  connected; legitimate Rust servers (Rustoria, Rusticated) tripped it, so
  `LIST_TIMING_CHECKS` is off for Rust.

What differs for SCUM (`scum.py`, `scum_master.py`):
- **Not on Steam's list, no A2S.** SCUM servers come from Gamepires' own master list, the
  one the in-game browser reads: proxies `proxy-1/2/3.scum.masterserver.info` port 405
  (`SCUM_MASTER_SERVERS`), one TCP request (`LST\0\0`) returns every server with name,
  players, slots, version, in-game time, ticks per second, server class, flags and play style
  (record layout in `scum_master.py`, following GameQ). A check is that one request, so the
  list's count is stored as both the listed and the server's own count, and there are no
  player lists (no fake-list check, no restart detection).
- **Official servers by name.** Gamepires' own servers are called "SCUM Server Official ..."
  (Beginner, Hardcore, ...); `is_official` is set from that, everything else is community.
- **Tags from the name**, where SCUM admins advertise their rules: `pvp`, `pve`, `pvp-pve`,
  `vanilla`, `hardcore`, `roleplay`, `beginner`, `modded`, `loot:x<n>` (multipliers 1-50 such
  as "x3" or "5x"), plus `playstyle:<n>` from the record.
- **Record fields kept** in `servers.settings` (`server_class`, `playstyle`, `flags`, `tps`,
  `time`, `record`). Flag 0x02 is the password lock (`passwordProtected` in the launcher feed); the
  other meanings aren't documented: the full scan logs how they're spread
  for official and community servers, and `SCUM sample:` lines, to work them out.
- **No Workshop**: mods are copied onto servers by hand, so mod lists, DZSA and change notes
  are off.

What differs for 7 Days to Die (`sdtd.py`):
- **Settings, not keywords.** Its servers answer `A2S_RULES` with their settings as plain
  key/value pairs (description, website, region, language, difficulty, world, version, PvP
  mode, Easy Anti-Cheat, crossplay, password, the server's clock). The full daily scan fetches
  them; every key is kept as sent in `servers.settings` (and `server_current.settings`, shown
  by the API), and the useful ones become tags: `language:english`, `region:europe`,
  `difficulty:3`, `pvp:no_killing`, `eac`, `crossplay`, `password`, `modded`. A Discord link
  in the website or description fills `servers.discord`.
- **Names in GBK.** Some Chinese servers send names in the older GBK encoding, which read as
  UTF-8 gives replacement characters and slipped past the Chinese-name filter. `a2s.decode_text`
  reads a name as GB18030 only when UTF-8 fails, every non-ASCII run is an even number of bytes
  in 0xA1-0xFE, and the result has at least two Chinese characters; accented Latin-1 names fail
  that test and are unchanged. Applies to every game.
- **No official servers, no Workshop mods** (client mods are installed by hand or with a mod
  launcher), so mod lists, DZSA and change notes are off, and every server is "community" (also those
  that don't answer the settings query).
- **Listing farms.** Its public list has the same Chinese-named farms with implausible player
  counts as DayZ; the same farm, fake-network and name-script rules remove them.
- **Steam list splits**: by the built-in and common pre-generated worlds (Navezgane,
  PregenNNkNN), then players, password, VAC, OS and dedicated.

### Full daily scan

1. Fetch every DayZ server from the Steam Web API (`IGameServersService/GetServerList`). Steam caps one request at 10,000, so capped requests are split by map, then by yes/no filters. A split is used only if its two halves really add up (some filters silently return nothing), and capped responses are always kept, so a bad split can never lose servers.
2. Query each server with `A2S_INFO` and `A2S_RULES`, paced at `QUERY_RATE` servers per second.
3. Decode the mod list DayZ packs into `A2S_RULES`; where that fails, ask the DZSA launcher API.
4. Fetch Workshop details (title, author, size, subscribers, dependencies, removed/banned) for new or stale mods.
5. Record Steam's own DayZ player count for the inflation sanity check.
6. Write servers, name history, daily snapshots, per-check player counts, mods and per-day server mods.

### Server tags and map names

Every check also reads the tag string DayZ servers publish: first or third person, BattlEye,
official (Bohemia's public hive) or community (`privHive`), modded, login queue size, day and
night time acceleration, and in-game time. Raw map values are also turned into one display
name per map (`enoch` → Livonia, `chernarusplusgloom` → Chernarus). If a server reports no
map, the scanner guesses it from the server name.

### Light check

Every 2 hours: the Steam server list plus one `A2S_INFO` per server, and the player list
(`A2S_PLAYER`) from every server with players. Records Steam's and the server's own player
counts side by side, which phase 2 uses to spot fake servers.

DayZ light checks also read the mod list (`A2S_RULES`, DZSA as fallback) of every server with
players (`LIGHT_MOD_LISTS=1`), so busy servers' lists are at most 2 hours old. Each server keeps
its current list in load order (`servers.mod_ids`, with each mod's hash in `mod_hashes`), the
DLC it needs (`dlcs`, e.g. `livonia`, `frostline`; never stored as mods), when it was read
(`mods_checked_at`) and when it last changed (`mods_changed_at`). Mods on busy servers get
fresh Workshop details (title, size, update date, preview image, short description) every
`WORKSHOP_BUSY_REFRESH_HOURS` (1.75), so a launcher sees an update within about 2 hours.

**Mod version test (`mod_versions.py`).** After every DayZ check, each (mod, hash) pair servers
report is kept in `mod_hashes` (first/last seen, servers). For each Workshop update seen since
then, it checks whether a new hash appeared for that mod within 24 hours (servers pick up an
update at their next restart). After 20 settled updates the verdict is `tracks_version` (≥ 80 %
got a new hash: the hash tells which version a server runs, so outdated servers can be flagged),
`fixed` (≤ 20 %) or `unclear`. Logged as `LAUNCHERDB_MODHASH` after each check; full report with
examples at `GET /v1/dayz/admin/mod-hashes` (owner).
Result (12 Dec 2026): 715 of 754 updates (95 %) brought a new hash, so the hash follows the
version.

**Outdated mods.** After every DayZ check `mod_current` holds each mod's current version: the hash
first seen after its latest Workshop update (`after_update`). Servers still on a hash from before
that update get the mod in `servers.mods_outdated`: a player whose launcher has the Workshop's
version may not be able to join (DayZ refuses unequal mods on servers that enforce them, and can
kick for data verification errors; elsewhere they may join with possible issues). Until a new hash shows up the update is `update_pending` (nothing
flagged); after 24 hours without one it only changed the Workshop page. Mods with no update since
tracking began are `only` (one hash) or `majority` (several, none known to be newer; nothing
flagged). Shown as `modsOutdated` in the launcher feed, `outdated` per mod in server detail, and
counts plus the most outdated mods in the owner report.

Checks on the reading itself (in `LAUNCHERDB_MODHASH` and the owner report): mods with several
hashes by pattern (`one_main`: most servers on one hash, the rest likely old versions;
`per_server`: nearly every server its own hash, so flags on that mod are doubtful; `split`), new
hashes seen with and without a Workshop update in the 48 hours before (inflated by servers read
for the first time), the same server's hash for the same mod yesterday vs today, changed with or
without an update (`same_server`, the real test; changes without one split into moves to a hash other servers already had, i.e. catching up to a known version, and moves to a hash nobody had), and servers flagged for over 2 days.

Start-up history imports are spaced per game (DayZ 2 min, Rust 7, 7DTD 12, SCUM 17;
`STARTUP_IMPORTS_DELAY_MIN`) so a deploy doesn't hit the BattleMetrics rate limit.

**Empty IP farms (`ip_farms.py`, DayZ).** An IP with 12+ listed servers where not one had a real
player in 7 days (with at least 3 days of our checks) is a farm: its servers are marked
`excluded = 'empty_ip_farm'` and leave the feed, stats and reports. Checked after every analysis;
the IP comes back as soon as any of its servers gets a player. Servers marked `genuine` are never
hidden. The owner status page lists the flagged IPs (`empty_ip_farms`).

**Last 24 hours in every status line.** Each `LAUNCHERDB_SUMMARY_<GAME>` line (written after every
check and import) carries `last_24h`: per run kind the runs that finished, failed or never finished,
the range of servers listed and answered, the longest gap between light checks, the last five
failures, and how many servers are hidden and why. The log reader only keeps about 300 lines (two
hours of DayZ), so the latest line alone shows how the whole day went.

**Keys stay out of logs (`redact.py`).** Every log line (tracebacks included) and every stored run
error is passed through `redact()`: the values of the secret environment variables are replaced
with `***`, and anything shaped like `key=`, `token=` or `Bearer ...` is masked. Errors stored
before this are cleaned when the schema is applied at start-up.

**Suspect player counts (`suspect_counts.py`), measured only.** Over the last 3 days: servers
whose own count averages 10+ while Steam's list shows far fewer (or none), and servers whose
login queue is always exactly their player count. Nothing is hidden or recounted; owners see the
list at `GET /v1/{game}/admin/suspect-counts`, and a compact version (counts and the top five IPs)
is in every status line. Rule since 18 Dec 2026: a server showing **both** signs is marked
`inflated_count` and counted at Steam's figure everywhere (its checks are stored with
`list_verdict = 'inflated'`, and its last 14 days are re-marked). Nothing is hidden, and a server
that stops showing both signs counts normally again. On Rust, since 25 Dec 2026, so is a server where
Steam shows under 30% of the players and the typical player has been connected for over 24 hours
(`conn_times.py`): counted at Steam's figure, still visible, trust score untouched, never Facepunch's own.
Log: `LAUNCHERDB_IDLE_RUST`.

**Project Zomboid (`pz.py`, schema `pz`, service `scanner-pz`).** Steam lists 17,000+ Project
Zomboid servers, nearly all friends' games tagged `hidden` or `hosted` (run from a player's own
game); only public dedicated servers are kept. Build, PvP, modded and whitelist come from the
A2S keywords every check (A2S's version field always says 1.0.0.0); the daily full scan reads
A2S_RULES: mod count and internal mod names (not Workshop IDs), last wipe (exact), open/public,
and the description (markup removed; Discord links picked up). Checks at :52 on odd hours,
imports at :28 every 4 hours from 02:28, full scan 10:12 (UTC).

**SCUM frozen lists.** On 20 Dec 2026 SCUM's master list stopped updating for 14+ hours while
every proxy kept answering with the same snapshot. Each check now asks all proxies, fingerprints
the list by its sorted contents, and refuses a list any proxy already served in the last 6 checks
(error `list stale: ...`, counted in `list_health.refused`); the fingerprints are kept in meta
across restarts. The copies stored that day were removed once (`scum_cleanup.py`).

**ARK: Survival Ascended (`asa.py`, schema `asa`, service `scanner-asa`).** ASA servers aren't on
Steam's list and can't be queried by address (they register with Epic Online Services). Each
check reads Wildcard's two public lists instead: every official server (~3,000) and the
unofficial servers hosted at Nitrado (~47,000, of which ~36,000 are empty password-protected
rentals: left out, counted in the log). Servers at other hosts or self-hosted aren't covered: in
Dec 2026 the two lists held about a third of the players BattleMetrics counts. Kept per server:
official, PvE/PvP, password, BattlEye, platforms (`crossplay`, `pc-only`, `console-only`),
cluster, in-game day, build, mod IDs (CurseForge, names not looked up). No farm split (the lists
can't be flooded). Checks at :52 on even hours, imports at :08 every 4 hours, full scan 11:32
(UTC); a check takes about 20 seconds.

BattleMetrics history for ARK is capped: only servers that reached 10+ players in the last 3
days, at most 300 per run, busiest first (`BM_MIN_PEAK`, `BM_MAX_SERVERS`; other games: any
player, up to 4,000). ARK's first day without a cap added 1.5 GB.

**Mod history for ARK and Project Zomboid (`mod_usage.py`).** Like DayZ, each server's mod list
goes into `server_mods` (one row per server, mod and day, in load order), so adds and drops are
kept. ARK: CurseForge project IDs from Wildcard's lists, every check (names need CurseForge's API,
not used yet: its terms don't allow storing what it returns without permission). Zomboid:
internal mod names from A2S_RULES, daily full scan; the id is a 12-digit key of the name
(`pz.mod_key`), the name is in `mods.name_on_servers`. Daily report: most-used mods, mods on busy
servers (7-day average 10+ players), adds and drops over 7 days, movers once there are 7 days of
history; logged as `LAUNCHERDB_MODUSAGE_ASA` / `_PZ`, full report at
`GET /v1/{asa|pz}/admin/mod-usage` (owner). `GET /v1/{game}/mods` and `/mods/{id}` work for
`asa` and `pz` too. Rust, 7 Days to Die and SCUM don't publish mod lists.

**Busy hours (`busy.py`).** Once a day each server gets its typical player count per 2-hour slot of
the day (UTC, 12 values; median of our own checks over 14 days, slots with under 3 checks empty):
`servers.typical_players`. In the launcher feed as `typicalPlayers` + `busiestHourUtc`, in server
detail as `typical_players_utc`. With the restart schedule the feed also gives `nextRestartAt`.

**Weekly mod figures (`mod_weekly.py`, DayZ).** What the public weekly mod report is written from:
most used mods, risers and fallers against 7 days before (by servers and by average players), new,
out-of-date and removed mods. Worked out daily, logged after every regular check as
`LAUNCHERDB_MODWEEKLY`.

**Daily mod report (`mod_report.py`, DayZ).** Once a day after a check: Workshop keep rates
(current / lifetime subscribers) by upkeep, framework and tag; best and worst kept mods; popular
mods with no update for 2 years; removed mods still on servers; fastest-growing mods; mods most
often run out of date; and which mods go with busy servers, counting each network once (servers
sharing a Discord, or an IP or brand word plus most of their less common mods). Logged as
`LAUNCHERDB_MODREPORT`; owners read it at `GET /v1/dayz/admin/mod-report`. Patterns, not causes.

**Discord communities (`discord_invites.py`).** Invite links in server names, map names (common on
Rust) and descriptions (7 Days to Die, Zomboid, SCUM) are looked up with
Discord's public invite endpoint (name, approximate members and online) alongside the history
imports: at most 300 a run, 1.5 s apart, busiest servers first, refreshed every 3 days (dead
invites every 14). Every reading is kept in `discord_history` (one a day per community, from 25 Dec
2026), logged as `LAUNCHERDB_DISCORD`. `dsc.gg` short links are followed once to the real invite. The feed's `discord`
gains `name`, `members` and `online`; dead invites are dropped from it.

**Write churn.** Workshop details are fetched for busy mods every check, but the `mods` row is
only rewritten when its details change (or once a day for the counts); fetch times live in the
narrow `mod_fetches` table. Daily counts, dependencies, mod names and each server's daily mod rows
are likewise only written when they change.

### Hosting providers

With `IPINFO_TOKEN` set (a free IPinfo Lite token), each new server or farm IP is looked up
once (cached in `ip_info`, refreshed every 30 days). The lookup records the network owner (ASN,
name, domain), country and reverse DNS name. `hosting.PROVIDERS` turns those into a provider
name, checking the reverse DNS name first, so a game host that rents datacentre space is still
named. Unknown networks are listed in the status summary (`hosting.unmapped_networks`) so the
table can be extended. The table is re-applied to stored lookups at every start.

**Registered blocks (RDAP).** IP addresses are handed out in consecutive blocks, and the
regional registries (RIPE, ARIN, APNIC, LACNIC, AFRINIC) publish who holds each one. When a
datacentre leases a block to a customer, that customer often has its own sub-record. After each
scan, `rdap.py` looks up the block for IPs that don't have one yet (the registry comes from
IANA's bootstrap file). Results are cached per block in `ip_blocks` (60 days), so one lookup
covers every IP in the block. Lookups are capped at `RDAP_MAX_PER_RUN` (1,500) with low
concurrency, and a registry that rate-limits is skipped until the next run. The provider table
checks the block holder, netname and description right after reverse DNS, which names game hosts
renting space inside big datacentres. The status summary lists `reseller_candidates` (block
holders that differ from the network owner) and `port_steps` (the game-port spacing each host
uses). Set `RDAP_ENABLED=0` to turn this off.

**Attribution:** IPinfo Lite data is CC BY-SA 4.0. Any public page or API response that shows
it must credit IPinfo (for example "IP data by IPinfo", linking to ipinfo.io).

### Server farms

Steam lists over 200,000 DayZ servers, but most sit on a few hundred IPs that each publish up to
200 empty listings. At list time, an IP with at least `FARM_MIN_LISTINGS` (50) listings, of which
at least `FARM_EMPTY_SHARE` (95%) are empty, counts as a farm:

- Only `FARM_SAMPLE` (3) of its listings are queried, to see whether it answers at all.
- It is stored once in `farms` (listings, maps, sample names, how many are named in Chinese /
  Japanese / Korean characters, sample answers) and per day in `farm_daily`. It is not stored
  as hundreds of rows in `servers`.
- Listings on that IP that have players are kept as normal servers. Their trust score gets
  `on_farm_ip` (40 points).
- `daily_stats` and `scan_runs` record farm IPs and farm listings, next to the real server count.

### Player counts

Servers report their player count twice: to Steam's list and in their own reply. Many inflate
their own reply to rank higher in launchers. On 8 Dec 2026, servers claimed about 735,000 players
in total, while Steam listed about 21,000 (and Steam counted about 36,000 people playing DayZ).
Both raw figures are kept in `player_checks`.

The player list (A2S_PLAYER) settles which figure is true. The full scan asks every answering
server for its list, and light checks ask only servers claiming more players than Steam lists.
A claim is **confirmed** when the list has at least `PLAYER_LIST_MATCH` (70%) as many entries as
the claimed count, and **fake** when it doesn't (usually the list is empty). It is also fake
when most entries show 0 seconds connected, or nearly all joined in the same minute. DayZ
sends blank player names, so the rule counts entries, not names. On 9 Dec 2026, 416 honest
servers all returned non-empty lists, and none had names. So on DayZ a list of 20+ entries that
is at least `LIST_NAMED_FAKE` (90%) named, while Steam shows under `STEAM_SHARE_FAKE` (30%) of the
claim, is fake: on 21 Dec 2026 about 50 servers on 195.208.126.193 and 195.208.127.100 sent named
lists (every name with digits, the same names on both IPs, connected times frozen across 90 s) while
Steam showed 0 (`probe_lists.py`). When the rule changes, the scanner
re-judges the last 2 days of stored checks at start-up. Only counts are stored (`list_count`,
`list_named`, `list_zero_time`, `list_same_time`, `list_verdict`): player names never are.

Stats (`server_snapshots`, `daily_stats.players`) use the server's own count when its list
confirms it, otherwise the lower of the two figures.

### Extra light checks

`EXTRA_CHECKS_CRON` (cron lines separated by `;`) adds light checks between the scheduled ones. SCUM
(since 22 Dec 2026), ARK and Project Zomboid (23 Dec) are checked every 30 minutes (:22 and :52): their
whole check takes 20 seconds to 2 minutes. Set it to an empty value to switch them off. Things that
counted checks now go by time too: a short list is accepted as real only after 3 refusals over
4+ hours, and SCUM's frozen-list guard remembers 12 hours of lists.

### Quick checks (DayZ, Rust, 7 Days to Die)

`QUICK_CHECK_CRON` runs `quick.py` between the regular checks: it asks only feed servers that had
players in the last 24 hours, with no Steam list, mods or analysis. Counts go to `quick_checks` (14
days) and `server_current`, so the feed and the public history update every 30 minutes. Totals,
trust, restarts, reports and daily averages still use regular checks only. Each run logs
`Quick check: {...}`. A server that doesn't answer keeps its last state.

`BUSY_CHECK_CRON` runs the same thing at the 10-minute marks in between, for servers showing players
at the last check only. DayZ pauses while its regular check runs (about 15 minutes every two hours).
Public history: every check for `days=1`, one point per half hour for 7 and 14.

### Uptime

`uptime.py` keeps outages from every check, quick ones included: two misses in a row make an outage,
from the first miss to the next reply. Servers that drop off Steam's list are asked directly before
it counts. A check at which under 80% of the servers that were up answer is ignored. SCUM and ARK
can't be asked, so theirs is "on the game's own list"; ARK rentals with a password aren't tracked.
Tables `server_uptime` and `server_outages` (kept for good); started from the stored checks on
24 Dec 2026, where only a listed server that didn't answer counts as a miss (Steam's list leaves out servers
that are up); one unlisted for over a day is taken as gone until it is seen or answers again. Shown as `uptime` in the public
history and logged as `LAUNCHERDB_UPTIME`. The trust score doesn't use it.

### Left out of the feed

After every regular check `left_out.py` logs `LAUNCHERDB_LEFT_OUT`: servers Steam lists with players
that the feed doesn't show, by reason (excluded, duplicate, low trust, no answer), biggest first.

The first report (23 Dec 2026) led to three fixes: a listed server that doesn't answer our query
stays in the feed while Steam shows players; one that never answers but has 10+ players on Steam
isn't also marked down for uptime; and same-named servers with different player counts aren't
duplicates (`analysis.distinct`). A player list can't disprove a claim above `PLAYER_LIST_FULL`.
On Rust, a count above Steam's or above the slots costs nothing while Steam shows at least half of it
over the day (`analysis.counts_close`).

### Rust connected times (measured only)

Rust lists with bots do advance, so the DayZ rule doesn't fit. Since 22 Dec 2026 each Rust check
stores the list's median connected time (`player_checks.list_median`, seconds; no names) and logs
`LAUNCHERDB_CONNTIME_RUST`: that figure on servers Steam agrees with against servers it doesn't
back, and how many of each lie above 3/6/12/24/48 hours (`conn_times.py`). Since 26 Dec 2026 its `uptime` part compares each list with how long the server has
been up: players connected for longer than that can't be real. Measured only.

### Excluded servers

Servers named in Chinese characters are left out, because the launcher has no Chinese and its
players are mostly in the US and Europe: they are not stored or shown, and each check only counts them (`excluded_listings` in `scan_runs` and `daily_stats`). Servers stored before
this rule are kept but marked `servers.excluded = 'han_name'`, and are hidden from analysis and
stats. Japanese (kana) and Korean names are kept. A Japanese name written only in kanji can't
be told apart from Chinese, so it is left out too. The setting is `EXCLUDE_NAME_SCRIPTS` (default
`han`; add `kana` or `hangul`, or set it empty to keep everything).

`name_counts.py` counts how many of them are genuine: at each regular check it asks the ones listed
with players, keeps totals in `hidden_name_counts` and logs `LAUNCHERDB_HIDDEN_NAMES`. SCUM's can't
be confirmed (its list is the only source), so only obvious fakes are taken off there.

### Flat player counts (SCUM)

SCUM's list gives only a player number, so nothing can confirm it. Real busy servers go up and
down: on 22 Dec 2026 no single number made up more than 13% of a real server's checks, while on
six servers it made up 85-100%. `flat_counts.py` marks a server `excluded = 'flat_count'` when, over
7 days, it averages 20+ players with one number in at least half of 20+ checks spanning two days,
or when it claims more players than it has slots. It leaves the feed, charts and totals, its checks
are still stored, and it returns by itself once its numbers move. A `genuine` override wins.

Since 23 Dec 2026 also servers that never empty: 50+ players at peak and never under 75% of that
peak in 48 hours. Real servers drop at night (the steadiest real one went down to 30%).

### Mod list storage

`server_mod_lists` keeps one row per server for as long as its mod list stays the same (from_date to
to_date); `server_mods_on(day)` gives the lists of one day, a row per mod. It replaced `server_mods`
(a row per mod per day) on 23 Dec 2026. That table is no longer written; Mark wants it kept (24 Dec 2026),
so don't drop it.

### Change history

`changes.py` compares each server's settings with the last known ones after every regular check and
stores what changed in `server_changes` (name, map, version, slots, mods, tags and each game's own
settings), kept for good. Values that move by themselves aren't watched, and a field that flips 6+
times in a day stops adding rows. Logged as `LAUNCHERDB_CHANGES`. Started 23 Dec 2026.

### Hosting companies (owner only)

`hosts.py` counts, per host and day, servers that are new, gone, resold (same address, new tenant),
renamed or moved, from our own daily history. Estimates: a resale needs a completely different name
plus two other changes. Tables `host_daily`, `server_tenants` and `server_handovers` (with the evidence);
logged as `LAUNCHERDB_HOSTS`, daily counts at `GET /v1/{game}/admin/hosts`. Host names come from IPinfo
Lite, so anything published from this needs their credit.

**Monthly hosting report (`hosts_month.py`).** The same figures per calendar month, for all games: servers at the start
and end, players, new, gone, resold, moved. Worked out once a day for the running month, and for the month before until
the 16th. Logged as `LAUNCHERDB_HOSTS_MONTH`; `GET /v1/admin/hosting-report?month=2026-12` gives one readable Markdown
report, `GET /v1/{game}/admin/hosts/month` the figures. Owner only.

**Next Rust wipe (`wipe_next.py`).** An estimate per server, in the launcher feed as `rust.nextWipe` (Unix ms) and
`rust.nextWipeFrom`: `history` (its own past wipes keep a rhythm). Other kinds are worked out and measured but not shown. `null` when we can't say with some confidence or the
time has passed: going by the weekly tag alone was right to the day only 42% of the time. Once a day the rule is held against wipes that did happen: `LAUNCHERDB_NEXTWIPE` in the log.

**New maps (`new_maps.py`, DayZ).** Spots a map when its first servers appear and calls it launched when
it averages 20 players; the map's own Workshop mod tells a new map from an old one that came back.
Per day since the launch: servers, average and peak players, how full they are; also where its servers came
from, their mods, and which maps gained or lost share of all players. Once a day, kept for 90 days after a
launch, logged as `LAUNCHERDB_MAPS`. Public, no key: `GET /v1/stats/new-maps`. Owner only
(`/v1/dayz/admin/new-maps`): maps not launched yet, old maps that came back, maps whose mod we can't tell, and the
same communities' other servers.

**Game updates (`updates.py`).** Public, no key: `GET /v1/stats/updates` (all games, without hosting companies). `version_checks` keeps the versions running at every regular check, for
good, from 25 Dec 2026; older updates come from the daily snapshots. For each update: how many active
servers moved, stayed behind or stopped answering after 0, 1, 2, 3 and 7 days (with the usual share that
stops answering for comparison), the same per hosting company, hours to 50/80/90%, and players against the
week before. Logged as `LAUNCHERDB_UPDATES`, owner only at `GET /v1/{game}/admin/updates`.

**Wipe results (`wipes.py`).** Players in the 72 hours before each wipe and on days 1, 2, 3 and 7 after, in
`wipe_results`, also as a share of all the game's players at the same checks. Rust and Zomboid report the
time; on 7 Days to Die and ARK a wipe is the in-game day falling back to the start (from 25 Dec 2026).
DayZ and SCUM give no times and are left out. Medians by weekday, time, wipe schedule and size are logged
as `LAUNCHERDB_WIPES`, owner only at `GET /v1/{game}/admin/wipes`.

### Moved servers (measured only)

Servers are stored by IP and query port, so a move starts a new one. `moves.py` pairs addresses that
went away with new ones that look like the same server (Steam ID, name, mods, Discord, world ...),
scores them into `server_moves` and logs `LAUNCHERDB_MOVES`. If the old address comes back the match
was wrong (`old_returned`). Nothing uses the pairs yet.

### Fake networks

Some operators spread fake listings thinly across many IPs, staying under the farm threshold.
Looking at the whole network (ASN, from the hosting lookup) catches them. After every check,
`networks.py` flags a network when, over the last 24 hours, it has at least
`NETWORK_MIN_SERVERS` (100) listed servers and at most `NETWORK_MAX_ACTIVE_SHARE` (1%) of them had
any real player. The window must hold at least `NETWORK_MIN_CHECKS` (6) checks, so one quiet
night can't trigger it.

- Empty servers on a flagged network are marked `excluded = 'fake_network'`: kept, but hidden
  from analysis and stats.
- Servers there that had real players stay visible, with trust reason `on_fake_network` (30).
- `fake_networks` records each flagged network (servers, active servers, first/last flagged).
- Everything is re-evaluated after every check, so a network that starts showing players is
  unflagged and its servers come back.
- `NETWORK_ALLOWLIST` (comma-separated ASNs) and a manual `genuine` override are never excluded.

### Duplicates and trust score (phase 2)

After every full scan and light check, `analysis.py` recomputes this for every server listed in
the last day:

- **Duplicates.** Listings are grouped when they share Steam's server ID (confidence 100), or
  have the same fingerprint (name without clock/queue/player-count parts, map, slots, sorted
  mod list, version) on the same IP (90) or the same /24 network (75). The busiest listing is
  the main one; the rest point to it through `servers.main_server_id`, and `server_links` says
  how each was matched.
- **Trust score.** Starts at 100, and each warning sign takes points off. Every server's
  `trust_reasons` lists each one with its points and a plain explanation:

  | Code | Points | Meaning |
  | --- | --- | --- |
  | `on_farm_ip` | 40 | Shares an IP with a server farm |
  | `on_fake_network` | 30 | On a network flagged for many listings and almost no real players |
  | `not_answering` | 40 | Steam lists it, but it didn't answer a direct query in 24 hours |
  | `fake_player_list` | 45 | Claims more players than Steam lists, and its player list disproves it |
  | `list_confirms_players` | 0 | Claims more than Steam lists, but its player list backs it (shown, not penalised) |
  | `inflated_players` | 35 | The server's own reply claimed more players than Steam lists on most checks (15 if only some). Used only until the player list has been checked |
  | `steam_count_higher` | 10 | Steam listed more players than the server reports, on most checks |
  | `over_capacity` | 30 | More players than slots |
  | `crowded_ip` | 20 / 35 | Empty, on an IP with 25+ / 100+ listings |
  | `outdated_version` | 15 | Older game version than most servers run |
  | `low_uptime` | 25 / 10 | Answered under 50% / 80% of checks over 7 days (once 3+ days of data exist) |
  | `empty_all_day` | 5 | No players on any check in 24 hours |
  | `new_server` | 5 | First seen in the last week (once the database is over a week old) |

  Thresholds are settings (`IP_CROWD`, `IP_CROWD_HIGH`, `INFLATION_MARGIN`,
  `INFLATION_RATIO`, `TRUST_MIN_HISTORY_DAYS`). The daily score is also kept in
  `server_snapshots.trust_score`.
- **Manual override.** `override IP:PORT genuine|fake|clear` (query or game port). It wins over
  every rule.

### History kept after every check

- **Restarts** (`server_restarts`, `servers.restart_*`). A restart disconnects everyone, so
  when a busy server's longest-connected player joined after the previous check, and a group
  joined within minutes of each other, the server restarted at about *check time minus the
  longest connection* (a few minutes late, while players rejoin). From a week of these the
  scanner finds each server's schedule: every 2, 3, 4, 6, 8, 12 or 24 hours, and the first
  restart of the day in UTC (`restart_at_min`). Only servers with players can be measured. A
  server seen restarting only every other time reads as twice its real interval until more
  data comes in. A missed check between two answered ones is kept as `kind = 'offline'`, but
  isn't used for schedules (packet loss looks the same).
- **Reply time** (`player_checks.rtt_ms`, daily min / max / sum in `server_snapshots`). Time
  for the server to answer the first `A2S_INFO` request, measured from the VPS. DayZ answers
  on its server tick (about 50 ms), so one reading is network time plus 0–50 ms; the day's
  lowest reading (`rtt_ms_min`) is close to the network time from the VPS, and a high
  average against that minimum points at a server that lags. It is not a player's ping.
- **From server names** (`servers.discord`, `wipe_date`, `fresh_wipe_since`, history in
  `server_wipes`). Discord invites (`discord.gg/…`, `discord.com/invite/…`, `dsc.gg/…`):
  servers sharing one are usually the same community. Wipe dates next to a wipe word
  (`WIPE 05.12`, `Wiped 12/05`, `wipe 2026-12-05`, `5th Dec`, Russian `ВАЙП`), accepted from
  90 days back to 30 ahead. A name that only says "fresh wipe" is recorded as a claim from the
  day it first appeared.
- **Mod history** (`mod_daily`, `mod_updates`). Workshop subscribers, favourites and views per
  mod per day, and every update time Steam reports (with file size), for trending mods and
  for matching server problems to mod updates.
- **Permanent totals** (`check_totals`). One row per check for each server kind (official /
  community), overall, per map and per country: servers, answering, with players, honest
  players, claimed players, Steam's count, queue and average reply time. `player_checks` is
  trimmed after 90 days; these rows are kept for ever, for busiest-hour and growth charts.
- **Steam's own count** (`scan_runs.steam_total_players`, daily `steam_peak_players`). Steam's
  DayZ-wide player figure at every check, to compare with the real players on visible servers.

### History imports (every 4 hours at :23, and soon after start-up when there is work)

- **BattleMetrics** (`battlemetrics.py`, table `bm_history`, `servers.bm_id / bm_rank /
  bm_first_seen`). For servers our checks trust (score ≥ `BM_MIN_TRUST`, visible, had
  players in the last 3 days), matched on IP and port from BattleMetrics' DayZ list: player
  counts hourly for 30 days and daily for 90 days (its API refuses starts more than 90 days
  back), and daily downtime for 90 days, imported
  once per server (a range BattleMetrics rejects is halved and retried, and whatever it
  serves is kept). Servers the list doesn't match are looked up one by one: one search
  per IP (it matches every wanted server on that IP), then "IP:game port" for any still
  missing; every result is checked on IP and port. A server searched for and not found is
  searched again after 7 days. `bm_first_seen` is when BattleMetrics first saw the server. Needs
  `BM_TOKEN` (BattleMetrics refuses requests without one, checked 9 Dec 2026); 250 requests
  a minute with it. For our own gap-filling and checks:
  check BattleMetrics' terms before showing this data on the public site.
- **Workshop change notes** (`workshop_history.py`, `mod_updates.source = 'changelog'`). Every
  past update date for the top `CHANGELOG_TOP_MODS` (300) mods by servers using them, read
  once from their public change-note pages. Steam rate-limits these pages hard (refusals
  after about 20 quick requests, then a cool-down of several minutes), so it reads one page
  every 30 seconds, waits 10 minutes after a refusal, and stops after 150 pages a run; the
  top 300 take a day or two. Only dates are
  kept, not the notes.

## API (`launcherdb/api.py`, service `api`)

Read-only JSON for websites and launchers, every game in one service. Interactive docs at
`/docs` (OpenAPI at `/openapi.json`). Public address: `https://api.gamehubdb.io` (Cloudflare
Tunnel; Always Use HTTPS, TLS 1.2+). The container publishes no port, so the VPS's IP doesn't
answer web requests.

- **Data credit.** The `country` field, by-country stats and hosting details come from
  IPinfo Lite (CC BY-SA 4.0), so `/docs` and every answer containing them (`/v1/games`,
  servers, server detail, stats, mod detail) carry an `attribution` field with "IP address data
  powered by IPinfo". Key holders who show or pass on that data must keep the credit and share
  that data under the same licence. Nothing implies endorsement by Valve, Steam or game
  developers (Steam Web API terms). BattleMetrics history stays owner-only: its terms allow
  no public or commercial use without written permission.
- **Keys.** Every endpoint except `/v1/health` and the launcher feed needs a key in the `X-API-Key` header (or
  `?key=`). Only a SHA-256 of each key is stored (`api_keys`). `free` keys see visible servers,
  stats, mods and history; the `owner` key (from `API_OWNER_KEY`) also sees trust reasons,
  hosting, duplicates, recent checks and restarts, BattleMetrics figures and hidden servers,
  and manages keys. Make a key: `POST /v1/admin/keys {"name": "...", "per_minute": 60,
  "per_day": 10000}`; the key is shown once. Revoke: `DELETE /v1/admin/keys/{id}`.
- **Server owners (`owners.py`, `owner_api.py`, `/v1/owner/...`).** For the website: sign in with Steam, ask for a
  code for a server, put it in the server's name for one restart. Any check that reads the name links the server to the
  account, and `POST /v1/owner/claims/{id}/look` asks the server at once (not SCUM or ARK). One owner per server, the
  newest proof wins. When an address seems to have a new tenant (`server_handovers`, resold) or wasn't listed for 30
  days, the owner has to prove it again. Only our website's origin may use it (`OWNER_ORIGINS`), with a cookie its
  scripts can't read. Kept: Steam ID, sign-in times, servers; no name, e-mail or IP address. `DELETE /v1/owner/me`
  removes it all (backups keep it up to 30 days more). Tables are in the schema `owners`. With the owner key:
  `GET /v1/admin/owned-servers`, `DELETE /v1/admin/owned-servers/{game}/{id}`.
- **Owners' own pages (`owner_pages.py`).** An owner can write a description, rules, links, wipe and restart times, style
  tags and languages (`GET`/`PUT /v1/owner/servers/{game}/{id}/page`, choices at `/v1/owner/page-options`), and invite
  co-admins with links that work once (`.../invites`, `.../admins`). Plain text, checked by `clean()`; https links only.
  The banner (`PUT .../banner`, the file as the body, 5 MB) is made again by `banners.py` as a 1200 x 300 WebP of about
  100 KB at most, kept in `owners.banners` and served at `/v1/banners/{name}.webp`; the uploaded file isn't kept.
  Saving needs the `version` that was edited, so two people can't overwrite each other. It is kept apart from measured data
  and served apart: `GET /v1/servers/{id}/page?game=dayz`, no key. The page and its co-admins go when the owner does (server
  given up, account deleted, somebody else proved it) and isn't shown while the server has to be proved again. With the
  owner key: `GET /v1/admin/owner-pages`, `POST /v1/admin/owner-pages/{game}/{id} {"hidden": true, "why": "..."}`.
- **Limits.** Per key per minute and per day; usage is saved to `api_usage` every minute.
- **Caching.** Answers are cached 60 s and carry an `ETag`; send it in `If-None-Match` to get
  `304 Not Modified`. Data changes once per check (every 2 hours; SCUM, ARK and Project Zomboid every 30 minutes; DayZ, Rust and 7 Days to Die servers with recent players every 30 minutes, and those with players now about every 10, through quick checks).
- **Data.** `server_current` (each game's schema) holds every visible server as of the latest
  check with its honest player count, rebuilt after every check: the API never searches
  `player_checks` for the list. Visible = not a farm listing, fake network, excluded name,
  duplicate or overridden fake. Free keys get servers with trust ≥ 50 unless they ask for
  `min_trust`.

| Endpoint | What it returns |
| --- | --- |
| `GET /v1/health` | No key. Up, the last check per game and whether it has a problem, the running version, and whether the last backup worked. The team hub posts alerts from it. |
| `GET /v1/stats` | No key. Headline numbers per game for websites: servers in the list (same as the launcher feed), servers with players, players now, 24-hour peak, and DayZ mods in use. Updated once a minute; a few hundred bytes. |
| `GET /v1/servers` | No key. Launcher feed: every visible DayZ server (trust ≥ `FEED_MIN_TRUST`, 50) in the GameHub launcher's format, with `modNames`, `modSizes`, `modUpdated` and `modStatus` for the mods they use. `dlcs` as GameHub sets it: Sakhal → frostline, Nasdara → badlands. Built once a minute; `Cache-Control: public` so Cloudflare serves it. Fields: `launcherdb/gamehub.py`. |
| `GET /v1/servers?game=scum` | No key. SCUM launcher feed: servers from SCUM's own master list above the trust filter (address, players, version, country, region, official, playstyle, in-game time, wipe date, Discord). Same cache and ETag. |
| `GET /v1/servers?game=pz` | No key. Project Zomboid launcher feed: public dedicated servers above the trust filter (address, query port, map, build, password, PvP, modded, whitelist, mod count, wipe date, Discord). Mod names and the description are left out; launchers read them live from the server (A2S_RULES). Same cache and ETag. |
| `GET /v1/servers?game=asa` | No key. ARK: Survival Ascended launcher feed: official servers and Nitrado-hosted community servers above the trust filter (empty password-protected rentals left out): address, map, build, official, PvE, password, BattlEye, platforms, cluster ID, in-game day, CurseForge mod IDs, Discord. ARK servers can't be queried by address, so the feed carries everything; servers at other hosts aren't covered. Same cache and ETag. |
| `GET /v1/servers?game=rust` | No key. Rust launcher feed: address, query port, map, queue, official, password, trust, restarts, Discord, and a `rust` object with GameHub's `RustServerInfo` fields (last wipe, wipe cycle, team limit, gather rate from the name, modes, region). Same cache and ETag. |
| `GET /v1/servers?game=7dtd` | No key. 7 Days to Die launcher feed: address, query port, world, password, difficulty, PvP mode, language, EAC, crossplay, modded (null when the server never sent its settings), `sevenDays` (GameHub's `SevenDaysServerInfo`: world day and hour, killing mode, blood moon, XP, loot, day length, world size, land claims, zombies, EAC, password; from the Steam list at every check, left out when it can't be read), trust, Discord. Same cache and ETag. |
| `GET /v1/servers/{id}/history?game=dayz&days=7` | No key. Player chart for one server in a launcher feed (`game`: dayz, rust, 7dtd, scum, pz, asa; `days`: 1, 7 or 14). `points`: every check (`t` in ms, `players`, `maxPlayers`, `online: false` when it didn't answer); `daily`: average and peak per UTC day for up to 30 days; `peak24h`; `uptime`: percentage over 1, 7 and 30 days, days covered, last outage. Counts are the feed's corrected ones, from our own checks only (no BattleMetrics data). Cached 10 minutes with ETag; 60 requests a minute per visitor. |
| `POST /v1/servers/mods` | No key. Mod lists reported by the launcher, kept as sent (≤ 256 KB, 20 a minute per sender, no IP stored, deleted after 30 days) until the format is settled; not used yet. Answers 202. |
| `GET /v1/games` | Games with servers and players now. |
| `GET /v1/{game}/servers` | Servers. Filters: `search`, `map`, `country`, `official`, `modded`, `perspective`, `tag`, `online`, `min_players`, `min_trust`; `sort` = players / name / trust / wipe / new / queue; `limit` (≤ 1000), `offset`. |
| `GET /v1/{game}/servers/{id}` | One server: address, players, queue, tags, wipe, restart schedule and next restart, names it has used; DayZ mod list in load order. Owner: trust reasons, hosting, duplicates, recent checks. |
| `GET /v1/{game}/servers/{id}/history` | `resolution=day` (peak, average, uptime per day, up to 365 days) or `check` (every check, 14 days). |
| `GET /v1/{game}/stats` | Players and servers now, by kind, map and country; Steam's total; the 24-hour peak. |
| `GET /v1/{game}/stats/history` | Totals at every check, `days` back (kept permanently). |
| `GET /v1/dayz/mods`, `/v1/dayz/mods/{id}` | Mods by servers / players / subscribers / last update; one mod with the servers using it, its update dates and subscribers by day. |
| `GET/POST/DELETE /v1/admin/keys`, `GET /v1/admin/usage` | Owner: keys and usage. |
| `GET /v1/{game}/admin/networks`, `/providers` | Owner: flagged fake networks, hosting providers. |

`{game}` is `dayz`, `rust`, `7dtd` or `scum`.

## Deploy

Set two secrets, then start the stack:

```
POSTGRES_PASSWORD=...   # letters and digits only (it goes into a connection URL)
STEAM_API_KEY=...       # https://steamcommunity.com/dev/apikey
docker compose up -d
```

The scanner image is built and tested by GitHub Actions on every push to `main` and published to `ghcr.io/markmonk/launcherdb-scanner`. Redeploying the project pulls the newest image.

### Useful commands (on the server)

```
docker compose logs -f scanner                      # watch scans
docker compose exec scanner python -m launcherdb.main light   # run a light check now
docker compose exec scanner python -m launcherdb.main analyse # recompute duplicates and trust now
docker compose exec scanner python -m launcherdb.main override 1.2.3.4:2302 fake   # or genuine / clear
docker compose exec postgres psql -U launcherdb     # look at the data
```

```sql
SELECT kind, started_at, finished_at, servers_listed, servers_answered,
       rules_decoded, dzsa_used, mods_fetched, error
FROM scan_runs ORDER BY id DESC LIMIT 10;

-- lowest-trust servers and why
SELECT host(ip), game_port, current_name, trust_score, trust_reasons
FROM servers WHERE last_seen > now() - interval '1 day' ORDER BY trust_score LIMIT 20;
```

## Tests

```
cd scanner
pip install -r requirements.txt pytest pytest-asyncio
pytest                                   # parser and A2S tests
TEST_DATABASE_URL=postgresql://... pytest   # also the database round trip (wipes that database)
```

## Data sources and terms

- Steam Web API, used under the [Steam Web API Terms of Use](https://steamcommunity.com/dev/apiterms).
- A2S queries go only to servers Steam lists, on their listed query ports, at a limited rate.
- DZSA launcher API is used only as a fallback for mod lists.
- No player names or other personal data are collected.
