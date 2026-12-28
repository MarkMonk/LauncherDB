-- LauncherDB schema (phase 1). Safe to run repeatedly.

CREATE TABLE IF NOT EXISTS servers (
    id              BIGSERIAL PRIMARY KEY,
    game            TEXT        NOT NULL DEFAULT 'dayz',
    ip              INET        NOT NULL,
    query_port      INTEGER     NOT NULL,
    game_port       INTEGER,
    steam_id        TEXT,
    current_name    TEXT,
    map             TEXT,
    version         TEXT,
    first_seen      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_answered   TIMESTAMPTZ,
    -- Filled in by phase 2 (dedup + trust score)
    trust_score     SMALLINT,
    trust_reasons   JSONB,
    override        TEXT CHECK (override IN ('genuine', 'fake')),
    main_server_id  BIGINT REFERENCES servers(id),
    bm_id           TEXT,
    UNIQUE (game, ip, query_port)
);
CREATE INDEX IF NOT EXISTS servers_steam_id_idx ON servers (steam_id);
CREATE INDEX IF NOT EXISTS servers_last_seen_idx ON servers (last_seen);

CREATE TABLE IF NOT EXISTS server_names (
    server_id   BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    name        TEXT        NOT NULL,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (server_id, name)
);

-- One row per server per UTC day, updated by every full scan and light check.
CREATE TABLE IF NOT EXISTS server_snapshots (
    server_id       BIGINT   NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    date            DATE     NOT NULL,
    name            TEXT,
    map             TEXT,
    version         TEXT,
    max_players     INTEGER,
    perspective     TEXT,          -- '1PP', '3PP' or NULL when unknown
    password        BOOLEAN,
    players_peak    INTEGER  NOT NULL DEFAULT 0,
    players_sum     BIGINT   NOT NULL DEFAULT 0,
    checks          INTEGER  NOT NULL DEFAULT 0,
    answered_checks INTEGER  NOT NULL DEFAULT 0,
    PRIMARY KEY (server_id, date)
);

-- One row per server per check (full scan or light check). Rolled up after ~90 days.
CREATE TABLE IF NOT EXISTS player_checks (
    server_id      BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    checked_at     TIMESTAMPTZ NOT NULL,
    steam_players  INTEGER,
    a2s_players    INTEGER,
    max_players    INTEGER,
    online         BOOLEAN     NOT NULL,
    PRIMARY KEY (server_id, checked_at)
);
CREATE INDEX IF NOT EXISTS player_checks_time_idx ON player_checks (checked_at);

CREATE TABLE IF NOT EXISTS mods (
    workshop_id          BIGINT PRIMARY KEY,
    title                TEXT,
    author_steam_id      TEXT,
    tags                 TEXT[],
    file_size            BIGINT,
    created_at           TIMESTAMPTZ,
    updated_at           TIMESTAMPTZ,
    subscribers          INTEGER,
    lifetime_subscribers INTEGER,
    favourites           INTEGER,
    views                INTEGER,
    status               TEXT,       -- public / removed / banned / unknown
    name_on_servers      TEXT,       -- name as servers report it
    first_seen           TIMESTAMPTZ NOT NULL DEFAULT now(),
    details_fetched_at   TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mod_dependencies (
    mod_id           BIGINT NOT NULL REFERENCES mods(workshop_id) ON DELETE CASCADE,
    requires_mod_id  BIGINT NOT NULL,
    PRIMARY KEY (mod_id, requires_mod_id)
);

-- Which mods each server ran on each day, in load order.
CREATE TABLE IF NOT EXISTS server_mods (
    server_id   BIGINT  NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    mod_id      BIGINT  NOT NULL REFERENCES mods(workshop_id) ON DELETE CASCADE,
    date        DATE    NOT NULL,
    load_order  INTEGER NOT NULL,
    source      TEXT    NOT NULL,   -- 'a2s' or 'dzsa'
    PRIMARY KEY (server_id, mod_id, date)
);
CREATE INDEX IF NOT EXISTS server_mods_mod_date_idx ON server_mods (mod_id, date);

CREATE TABLE IF NOT EXISTS daily_stats (
    date                 DATE PRIMARY KEY,
    servers_listed       INTEGER,
    servers_answered     INTEGER,
    mod_lists_a2s        INTEGER,
    mod_lists_dzsa       INTEGER,
    steam_listed_players INTEGER,   -- sum of Steam-reported players
    a2s_players          INTEGER,   -- sum of directly queried players
    steam_total_players  INTEGER,   -- Steam's own concurrent count for DayZ
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id              BIGSERIAL PRIMARY KEY,
    kind            TEXT        NOT NULL,   -- 'full' or 'light'
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    servers_listed  INTEGER,
    servers_queried INTEGER,
    servers_answered INTEGER,
    rules_decoded   INTEGER,
    dzsa_used       INTEGER,
    mods_fetched    INTEGER,
    error           TEXT
);

-- Added 2026-12-08: DayZ server tags, official flag and map display names.
ALTER TABLE servers          ADD COLUMN IF NOT EXISTS map_name     TEXT;     -- display name, e.g. 'Livonia' for enoch
ALTER TABLE servers          ADD COLUMN IF NOT EXISTS is_official  BOOLEAN;  -- Bohemia public hive (no privHive tag)
ALTER TABLE servers          ADD COLUMN IF NOT EXISTS tags         TEXT[];   -- latest flag tags (battleye, privhive, mod, ...)
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS map_name     TEXT;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS official     BOOLEAN;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS battleye     BOOLEAN;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS modded       BOOLEAN;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS time_accel   REAL;     -- day time acceleration (etm)
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS night_accel  REAL;     -- night time acceleration (entm)
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS queue_peak   INTEGER;  -- highest login queue seen that day (lqs)
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS queue        INTEGER;  -- login queue at this check
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS game_time    TEXT;     -- in-game time HH:MM at this check
CREATE INDEX IF NOT EXISTS servers_map_name_idx ON servers (map_name);

-- Phase 2: duplicates and trust score (recomputed after every scan; see analysis.py).
ALTER TABLE servers          ADD COLUMN IF NOT EXISTS fingerprint      TEXT;
ALTER TABLE servers          ADD COLUMN IF NOT EXISTS trust_updated_at TIMESTAMPTZ;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS trust_score      SMALLINT;
CREATE INDEX IF NOT EXISTS servers_fingerprint_idx ON servers (fingerprint);
CREATE INDEX IF NOT EXISTS servers_main_server_idx ON servers (main_server_id);
CREATE INDEX IF NOT EXISTS servers_trust_idx       ON servers (trust_score);

-- Why a listing counts as a duplicate of another, and how sure that is.
CREATE TABLE IF NOT EXISTS server_links (
    server_id       BIGINT      PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    main_server_id  BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    method          TEXT        NOT NULL,  -- steam_id / fingerprint_same_ip / fingerprint_same_network
    confidence      SMALLINT    NOT NULL,  -- 0-100
    detail          TEXT,
    first_detected  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_detected   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS server_links_main_idx ON server_links (main_server_id);

-- Server farms: one row per IP that lists large numbers of empty servers (see farms.py).
CREATE TABLE IF NOT EXISTS farms (
    ip              INET        PRIMARY KEY,
    first_seen      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen       TIMESTAMPTZ NOT NULL DEFAULT now(),
    listings        INTEGER     NOT NULL,   -- at the latest check
    listings_peak   INTEGER     NOT NULL,   -- most ever seen
    empty_listings  INTEGER     NOT NULL,
    steam_players   INTEGER     NOT NULL,
    maps            TEXT[],
    name_samples    TEXT[],
    han_names       INTEGER     NOT NULL DEFAULT 0,  -- listings named in Chinese characters
    kana_names      INTEGER     NOT NULL DEFAULT 0,
    hangul_names    INTEGER     NOT NULL DEFAULT 0,
    sample_queried  INTEGER     NOT NULL DEFAULT 0,  -- latest check
    sample_answered INTEGER     NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS farms_last_seen_idx ON farms (last_seen);

CREATE TABLE IF NOT EXISTS farm_daily (
    ip             INET    NOT NULL,
    date           DATE    NOT NULL,
    listings_peak  INTEGER NOT NULL,
    checks         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ip, date)
);

ALTER TABLE daily_stats ADD COLUMN IF NOT EXISTS farm_ips        INTEGER;
ALTER TABLE daily_stats ADD COLUMN IF NOT EXISTS farm_listings   INTEGER;
ALTER TABLE scan_runs   ADD COLUMN IF NOT EXISTS steam_listings  INTEGER;  -- everything Steam listed
ALTER TABLE scan_runs   ADD COLUMN IF NOT EXISTS farm_ips        INTEGER;
ALTER TABLE scan_runs   ADD COLUMN IF NOT EXISTS farm_listings   INTEGER;

-- Servers left out on purpose (e.g. 'chinese_name'). Kept, but hidden from analysis and stats.
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS excluded          TEXT;
ALTER TABLE daily_stats ADD COLUMN IF NOT EXISTS excluded_listings INTEGER;
ALTER TABLE scan_runs   ADD COLUMN IF NOT EXISTS excluded_listings INTEGER;

-- Players counted as the lower of the server's own figure and Steam's (both raw sums stay too).
ALTER TABLE daily_stats ADD COLUMN IF NOT EXISTS players INTEGER;

-- Player list (A2S_PLAYER) check, counts only: player names are never stored.
ALTER TABLE player_checks ADD COLUMN IF NOT EXISTS list_count     SMALLINT;  -- entries returned
ALTER TABLE player_checks ADD COLUMN IF NOT EXISTS list_named     SMALLINT;  -- distinct non-blank names
ALTER TABLE player_checks ADD COLUMN IF NOT EXISTS list_zero_time SMALLINT;  -- connected under 1 second
ALTER TABLE player_checks ADD COLUMN IF NOT EXISTS list_same_time SMALLINT;  -- largest same-minute group
ALTER TABLE player_checks ADD COLUMN IF NOT EXISTS list_verdict   TEXT;      -- confirmed / fake / NULL

-- Who hosts each IP (see hosting.py). Network data: IPinfo Lite, CC BY-SA 4.0 (credit IPinfo).
CREATE TABLE IF NOT EXISTS ip_info (
    ip             INET        PRIMARY KEY,
    asn            INTEGER,
    as_name        TEXT,
    as_domain      TEXT,
    country        TEXT,        -- two-letter code
    ptr            TEXT,        -- reverse DNS name
    provider       TEXT,        -- e.g. 'Nitrado', 'OVHcloud'; NULL = not in the provider table
    provider_kind  TEXT,        -- game_host / datacentre
    looked_up_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ip_info_provider_idx ON ip_info (provider);

-- Networks (ASNs) flagged as fake: many listed servers, almost no real players (networks.py).
CREATE TABLE IF NOT EXISTS fake_networks (
    asn               INTEGER     PRIMARY KEY,
    as_name           TEXT,
    servers           INTEGER     NOT NULL,  -- listed in the last 24h when last evaluated
    active_servers    INTEGER     NOT NULL,  -- of those, with any real player
    players_peak_sum  INTEGER     NOT NULL,
    first_flagged     TIMESTAMPTZ NOT NULL,
    last_flagged      TIMESTAMPTZ NOT NULL,
    flagged           BOOLEAN     NOT NULL   -- currently flagged
);

-- Registered address blocks (RDAP), one row per block (see rdap.py).
CREATE TABLE IF NOT EXISTS ip_blocks (
    handle         TEXT        PRIMARY KEY,
    registry       TEXT,           -- RDAP base URL of the registry
    start_ip       INET        NOT NULL,
    end_ip         INET        NOT NULL,
    cidr           TEXT,
    netname        TEXT,
    org_name       TEXT,           -- registered holder of the block
    descr          TEXT,
    country        TEXT,
    parent_handle  TEXT,
    looked_up_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ip_blocks_range_idx ON ip_blocks (start_ip, end_ip);
ALTER TABLE ip_info ADD COLUMN IF NOT EXISTS block_handle       TEXT;
ALTER TABLE ip_info ADD COLUMN IF NOT EXISTS block_looked_up_at TIMESTAMPTZ;

-- Added 2026-12-09: restarts, reply times, name details, mod history, permanent totals.
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS rtt_ms           SMALLINT;  -- reply time from the scanner
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS list_longest     INTEGER;   -- longest connection, seconds
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS list_median      INTEGER;   -- median connection, seconds (Rust, conn_times.py)
ALTER TABLE player_checks    ADD COLUMN IF NOT EXISTS list_first_group SMALLINT;  -- joined within 10 min of the longest
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS rtt_ms_sum       BIGINT;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS rtt_checks       INTEGER;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS rtt_ms_min       SMALLINT;
ALTER TABLE server_snapshots ADD COLUMN IF NOT EXISTS rtt_ms_max       SMALLINT;

-- Restarts seen (see restarts.py) and each server's restart schedule (UTC).
CREATE TABLE IF NOT EXISTS server_restarts (
    server_id    BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    detected_at  TIMESTAMPTZ NOT NULL,   -- the check that revealed it
    restarted_at TIMESTAMPTZ NOT NULL,   -- estimate
    kind         TEXT        NOT NULL,   -- 'sessions' (player list) or 'offline' (missed one check)
    PRIMARY KEY (server_id, detected_at)
);
CREATE INDEX IF NOT EXISTS server_restarts_time_idx ON server_restarts (restarted_at);
ALTER TABLE servers ADD COLUMN IF NOT EXISTS restart_every_min  SMALLINT;
ALTER TABLE servers ADD COLUMN IF NOT EXISTS restart_at_min     SMALLINT;   -- first restart of the day, minutes after 00:00 UTC
ALTER TABLE servers ADD COLUMN IF NOT EXISTS restart_share      REAL;       -- share of seen restarts that fit
ALTER TABLE servers ADD COLUMN IF NOT EXISTS restart_events     SMALLINT;
ALTER TABLE servers ADD COLUMN IF NOT EXISTS restart_updated_at TIMESTAMPTZ;

-- Details from server names (see names.py).
ALTER TABLE servers ADD COLUMN IF NOT EXISTS discord          TEXT;   -- invite in the current name
ALTER TABLE servers ADD COLUMN IF NOT EXISTS wipe_date        DATE;   -- latest dated wipe named
ALTER TABLE servers ADD COLUMN IF NOT EXISTS fresh_wipe_since DATE;   -- first day of a current undated "fresh wipe" claim
CREATE INDEX IF NOT EXISTS servers_discord_idx ON servers (discord) WHERE discord IS NOT NULL;
CREATE TABLE IF NOT EXISTS server_wipes (
    server_id  BIGINT NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    wipe_date  DATE   NOT NULL,
    source     TEXT   NOT NULL,     -- 'dated' (date in the name), 'claim' (undated "fresh wipe"), 'born' (Rust wipe tag)
    first_seen TIMESTAMPTZ NOT NULL,
    last_seen  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (server_id, wipe_date)
);

-- Workshop history: one row per mod per day, and each update Steam reports.
CREATE TABLE IF NOT EXISTS mod_daily (
    mod_id               BIGINT  NOT NULL REFERENCES mods(workshop_id) ON DELETE CASCADE,
    date                 DATE    NOT NULL,
    subscribers          INTEGER,
    lifetime_subscribers INTEGER,
    favourites           INTEGER,
    views                INTEGER,
    PRIMARY KEY (mod_id, date)
);
CREATE TABLE IF NOT EXISTS mod_updates (
    mod_id     BIGINT      NOT NULL REFERENCES mods(workshop_id) ON DELETE CASCADE,
    updated_at TIMESTAMPTZ NOT NULL,
    file_size  BIGINT,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (mod_id, updated_at)
);
CREATE INDEX IF NOT EXISTS mod_updates_time_idx ON mod_updates (updated_at);

-- Totals per check, kept permanently (see totals.py). dim: 'all' (value ''), 'map', 'country'.
CREATE TABLE IF NOT EXISTS check_totals (
    checked_at      TIMESTAMPTZ NOT NULL,
    kind            TEXT        NOT NULL,   -- official / community / unknown
    dim             TEXT        NOT NULL,
    value           TEXT        NOT NULL,
    servers         INTEGER     NOT NULL,
    answered        INTEGER     NOT NULL,
    with_players    INTEGER     NOT NULL,
    players         INTEGER     NOT NULL,   -- honest
    claimed_players INTEGER     NOT NULL,   -- what servers said themselves
    steam_players   INTEGER     NOT NULL,
    queued          INTEGER     NOT NULL,
    rtt_ms_avg      SMALLINT,
    PRIMARY KEY (checked_at, kind, dim, value)
);

-- Added 2026-12-09 (2): Steam's own DayZ player count at every check, history imports.
ALTER TABLE scan_runs   ADD COLUMN IF NOT EXISTS steam_total_players INTEGER;  -- Steam-wide DayZ players at this check
ALTER TABLE daily_stats ADD COLUMN IF NOT EXISTS steam_peak_players  INTEGER;  -- highest of the day's checks

-- BattleMetrics (see battlemetrics.py). metric: 'players' or 'downtime'; resolution in minutes.
ALTER TABLE servers ADD COLUMN IF NOT EXISTS bm_first_seen    TIMESTAMPTZ;  -- when BattleMetrics first saw the server
ALTER TABLE servers ADD COLUMN IF NOT EXISTS bm_rank          INTEGER;
ALTER TABLE servers ADD COLUMN IF NOT EXISTS bm_backfilled_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS bm_history (
    server_id  BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    metric     TEXT        NOT NULL,
    resolution SMALLINT    NOT NULL,
    at         TIMESTAMPTZ NOT NULL,
    value      REAL,
    min_value  REAL,
    max_value  REAL,
    PRIMARY KEY (server_id, metric, resolution, at)
);

-- Workshop change notes (see workshop_history.py): update dates from before we started.
ALTER TABLE mod_updates ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'api';  -- 'api' or 'changelog'
ALTER TABLE mods ADD COLUMN IF NOT EXISTS changelog_fetched_at TIMESTAMPTZ;
ALTER TABLE mods ADD COLUMN IF NOT EXISTS changelog_entries    INTEGER;   -- total Steam reports
ALTER TABLE servers ADD COLUMN IF NOT EXISTS bm_searched_at TIMESTAMPTZ;  -- last one-by-one BattleMetrics search

-- Added 2026-12-10: games other than DayZ (each in its own schema, see config.GAMES).
ALTER TABLE servers ADD COLUMN IF NOT EXISTS wiped_at TIMESTAMPTZ;   -- exact last wipe, where reported (Rust)

-- Added 2026-12-10 (2): the API (see current.py and api.py).
-- One row per visible server as of the latest check, rebuilt after every check, so the API
-- reads ready rows instead of searching player_checks.
CREATE TABLE IF NOT EXISTS server_current (
    server_id         BIGINT PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    checked_at        TIMESTAMPTZ NOT NULL,
    name              TEXT,
    ip                INET        NOT NULL,
    game_port         INTEGER,
    query_port        INTEGER     NOT NULL,
    map               TEXT,
    version           TEXT,
    online            BOOLEAN     NOT NULL,
    players           INTEGER,     -- honest count
    max_players       INTEGER,
    queue             INTEGER,
    official          BOOLEAN,
    modded            BOOLEAN,
    perspective       TEXT,
    password          BOOLEAN,
    country           TEXT,
    tags              TEXT[],
    trust_score       SMALLINT,
    wipe_date         DATE,
    wiped_at          TIMESTAMPTZ,
    restart_every_min SMALLINT,
    restart_at_min    SMALLINT,
    discord           TEXT,
    first_seen        TIMESTAMPTZ,
    rtt_ms            SMALLINT,
    mods              INTEGER,     -- mods on the latest list (DayZ)
    peak_today        INTEGER,
    players_avg_7d    REAL
);
CREATE INDEX IF NOT EXISTS server_current_players_idx ON server_current (players DESC);
CREATE INDEX IF NOT EXISTS server_current_map_idx ON server_current (map);

-- API keys live in the DayZ (public) schema only and are shared by every game.
-- Only a SHA-256 of each key is kept. tier: 'free' (public data) or 'owner' (everything).
CREATE TABLE IF NOT EXISTS api_keys (
    id           BIGSERIAL PRIMARY KEY,
    key_hash     TEXT        NOT NULL UNIQUE,
    key_prefix   TEXT        NOT NULL,          -- first characters, to tell keys apart
    name         TEXT        NOT NULL,
    contact      TEXT,
    tier         TEXT        NOT NULL DEFAULT 'free' CHECK (tier IN ('free', 'owner')),
    per_minute   INTEGER     NOT NULL DEFAULT 60,
    per_day      INTEGER     NOT NULL DEFAULT 10000,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at   TIMESTAMPTZ,
    last_used_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS api_usage (
    key_id   BIGINT  NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
    date     DATE    NOT NULL,
    endpoint TEXT    NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, date, endpoint)
);

-- Added 2026-12-10 (3): 7 Days to Die (schema sdtd). Its settings come from A2S_RULES.
ALTER TABLE servers        ADD COLUMN IF NOT EXISTS settings    JSONB;        -- every rule as sent (7DTD)
ALTER TABLE servers        ADD COLUMN IF NOT EXISTS settings_at TIMESTAMPTZ;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS settings    JSONB;

-- Small key/value settings the scanner keeps for itself (e.g. which name-parser version last
-- re-read the stored names, so a restart doesn't redo it).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- DayZ mods in more depth (for launchers): each server's current list (with the hash the
-- server reports per mod and the DLC it needs), when it was read and when it last changed;
-- Workshop preview image and short description; when a server last had players.
ALTER TABLE server_mods ADD COLUMN IF NOT EXISTS hash BIGINT;               -- per-mod hash the server reports
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS mod_ids        BIGINT[];   -- current list, load order
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS mod_hashes     BIGINT[];
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS dlcs           TEXT[];     -- livonia, frostline, badlands, ...
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS mods_checked_at TIMESTAMPTZ;
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS mods_changed_at TIMESTAMPTZ;
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS mods_source    TEXT;       -- a2s / dzsa
ALTER TABLE servers     ADD COLUMN IF NOT EXISTS last_populated TIMESTAMPTZ;
ALTER TABLE mods        ADD COLUMN IF NOT EXISTS preview_url    TEXT;
ALTER TABLE mods        ADD COLUMN IF NOT EXISTS short_description TEXT;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS map_raw         TEXT;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS game_time       TEXT;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS battleye        BOOLEAN;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS mod_ids         BIGINT[];
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS dlcs            TEXT[];
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS mods_checked_at TIMESTAMPTZ;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS mods_changed_at TIMESTAMPTZ;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS last_populated  TIMESTAMPTZ;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS mods_outdated   BIGINT[];

-- Mod lists the GameHub launcher posts to /v1/servers/mods, kept as sent for review (no
-- client IP or other details). Old rows are deleted by roll-ups after 30 days.
CREATE TABLE IF NOT EXISTS launcher_reports (
    id          BIGSERIAL   PRIMARY KEY,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    bytes       INTEGER     NOT NULL,
    body        JSONB
);

-- Each hash DayZ servers report for a mod (A2S_RULES), with when it was first and last seen and on
-- how many servers at the last sighting. Used to test whether the hash follows the mod's Workshop
-- version (mod_versions.py).
CREATE TABLE IF NOT EXISTS mod_hashes (
    mod_id     BIGINT      NOT NULL,
    hash       BIGINT      NOT NULL,
    first_seen TIMESTAMPTZ NOT NULL,
    last_seen  TIMESTAMPTZ NOT NULL,
    servers    INTEGER     NOT NULL,
    PRIMARY KEY (mod_id, hash)
);

-- When each mod's Workshop details were last fetched. Kept apart from the wide mods row so the
-- 2-hourly refresh of busy mods doesn't rewrite every row (mods is only rewritten when its
-- details change, or once a day for the counts).
CREATE TABLE IF NOT EXISTS mod_fetches (
    mod_id     BIGINT      PRIMARY KEY,
    fetched_at TIMESTAMPTZ NOT NULL
);

-- Each mod's current version (hash) as servers show it, and how sure we are (mod_versions.py).
CREATE TABLE IF NOT EXISTS mod_current (
    mod_id        BIGINT      PRIMARY KEY,
    hash          BIGINT,                 -- NULL while an update is pending
    basis         TEXT        NOT NULL,   -- after_update, update_pending, only, majority
    latest_update TIMESTAMPTZ,            -- the mod's latest Workshop update
    current_since TIMESTAMPTZ,            -- when the current hash was first seen
    servers       INTEGER     NOT NULL,   -- servers on the current hash in the latest check
    other_servers INTEGER     NOT NULL,   -- servers on any other hash
    computed_at   TIMESTAMPTZ NOT NULL
);
-- Mods a server runs in a version older than the Workshop's (load order), as of its last A2S read.
ALTER TABLE servers ADD COLUMN IF NOT EXISTS mods_outdated BIGINT[];

-- Lookups by day (latest lists for server_current, yesterday vs today in mod_versions).
CREATE INDEX IF NOT EXISTS server_mods_date_idx ON server_mods (date);

-- Typical honest players per 2-hour slot of the day (UTC, 12 values), last 14 days (busy.py).
ALTER TABLE servers ADD COLUMN IF NOT EXISTS typical_players INTEGER[];
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS typical_players INTEGER[];

-- Discord communities behind invite links in server names (discord_invites.py).
CREATE TABLE IF NOT EXISTS discord_invites (
    link       TEXT        PRIMARY KEY,   -- as stored in servers.discord, e.g. discord.gg/AbC12
    code       TEXT,                      -- the Discord invite code (resolved for dsc.gg links)
    guild_id   TEXT,
    guild_name TEXT,
    members    INTEGER,                   -- approximate, from Discord
    online     INTEGER,                   -- approximate, from Discord
    status     TEXT        NOT NULL,      -- ok / invalid / unresolved / error
    checked_at TIMESTAMPTZ NOT NULL
);

-- Every reading of a community's size, kept for good: one row per community per day it was looked up
-- (the day's last reading). Starts from the readings discord_invites held on 25 Dec 2026.
CREATE TABLE IF NOT EXISTS discord_history (
    guild_id   TEXT        NOT NULL,
    date       DATE        NOT NULL,      -- UTC
    members    INTEGER     NOT NULL,      -- approximate, from Discord
    online     INTEGER,                   -- approximate; swings with the time of day (checked_at)
    checked_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (guild_id, date)
);
INSERT INTO discord_history (guild_id, date, members, online, checked_at)
SELECT DISTINCT ON (guild_id, (checked_at AT TIME ZONE 'UTC')::date)
       guild_id, (checked_at AT TIME ZONE 'UTC')::date, members, online, checked_at
FROM discord_invites WHERE status = 'ok' AND guild_id IS NOT NULL AND members IS NOT NULL
ORDER BY guild_id, (checked_at AT TIME ZONE 'UTC')::date, checked_at DESC
ON CONFLICT DO NOTHING;

-- Keys in stored run errors (an HTTP error's URL carried the Steam key, Dec 2026); redact.py masks new ones.
UPDATE scan_runs SET error = regexp_replace(error, '((?:api_?key|key|access_token|token|password|secret)=)[^&\s''"<>]+', '\1***', 'gi')
WHERE error ~* '(key|token|password|secret)=[^*]';

-- Server inflates its own player count (both signs in suspect_counts.py): counted at Steam's figure.
ALTER TABLE servers ADD COLUMN IF NOT EXISTS inflated_count BOOLEAN NOT NULL DEFAULT false;

-- Quick checks between regular ones (quick.py): honest count of servers that had players in the
-- last day. Kept 14 days; only the feed and the public history charts use them.
CREATE TABLE IF NOT EXISTS quick_checks (
    server_id   BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    checked_at  TIMESTAMPTZ NOT NULL,
    players     INTEGER     NOT NULL,
    max_players INTEGER,
    PRIMARY KEY (server_id, checked_at)
);
CREATE INDEX IF NOT EXISTS quick_checks_time_idx ON quick_checks (checked_at);

-- 7 Days to Die: world settings from the Steam list entry, refreshed every regular check (sdtd_list.py).
ALTER TABLE servers        ADD COLUMN IF NOT EXISTS list_info JSONB;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS list_info JSONB;

-- Servers hidden by name (EXCLUDE_NAME_SCRIPTS): how many are genuine, totals per check (name_counts.py).
CREATE TABLE IF NOT EXISTS hidden_name_counts (
    checked_at      TIMESTAMPTZ PRIMARY KEY,
    hidden          INTEGER NOT NULL,
    with_players    INTEGER NOT NULL,
    listed_players  INTEGER NOT NULL,
    genuine         INTEGER NOT NULL,
    genuine_players INTEGER NOT NULL,
    genuine_10plus  INTEGER NOT NULL
);

-- Change history (changes.py): the watched values last seen per server, and one row per change.
CREATE TABLE IF NOT EXISTS server_state (
    server_id  BIGINT      PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    state      JSONB       NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS server_changes (
    server_id  BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    changed_at TIMESTAMPTZ NOT NULL,   -- the check that saw it
    field      TEXT        NOT NULL,
    old_value  JSONB,                  -- lists (mods, tags): only the items removed
    new_value  JSONB,                  -- lists: only the items added
    PRIMARY KEY (server_id, changed_at, field)
);
CREATE INDEX IF NOT EXISTS server_changes_time_idx ON server_changes (changed_at);

-- Likely moves to another address (moves.py). Measured only: nothing reads this yet.
CREATE TABLE IF NOT EXISTS server_moves (
    old_id         BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    new_id         BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    old_last_seen  TIMESTAMPTZ NOT NULL,
    new_first_seen TIMESTAMPTZ NOT NULL,
    score          SMALLINT    NOT NULL,
    why            JSONB       NOT NULL,
    found_at       TIMESTAMPTZ NOT NULL,
    old_returned   TIMESTAMPTZ,        -- old address listed again: the match was wrong
    PRIMARY KEY (old_id, new_id)
);

-- Mod lists, one row per server for as long as its list stays the same (db.record_mods). Replaces the
-- one row per mod per day of server_mods, which is copied over once (db.migrate_mod_lists) and no
-- longer written. A day's last list counts for that day; days the list wasn't read are not covered.
CREATE TABLE IF NOT EXISTS server_mod_lists (
    server_id BIGINT   NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    from_date DATE     NOT NULL,
    to_date   DATE     NOT NULL,
    source    TEXT     NOT NULL,   -- a2s / dzsa / list / rules
    mod_ids   BIGINT[] NOT NULL,   -- load order, each mod once; empty = no mods
    hashes    BIGINT[],            -- same order; NULL where the source has none
    PRIMARY KEY (server_id, from_date)
);
CREATE OR REPLACE FUNCTION server_mods_on(d DATE)
RETURNS TABLE (server_id BIGINT, mod_id BIGINT, load_order INTEGER, source TEXT, hash BIGINT)
LANGUAGE sql STABLE AS $$
    SELECT l.server_id, m.mod_id, (m.o - 1)::int, l.source, m.hash
    FROM server_mod_lists l, unnest(l.mod_ids, l.hashes) WITH ORDINALITY AS m(mod_id, hash, o)
    WHERE d BETWEEN l.from_date AND l.to_date
$$;

-- Uptime (uptime.py): a row per server that has answered us, and one per outage (two misses in a
-- row, until the next reply). Kept for good.
CREATE TABLE IF NOT EXISTS server_uptime (
    server_id  BIGINT      PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    since      TIMESTAMPTZ NOT NULL,   -- tracked from
    first_miss TIMESTAMPTZ,            -- set while it isn't answering
    down_since TIMESTAMPTZ             -- set from the second miss
);
CREATE TABLE IF NOT EXISTS server_outages (
    server_id  BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at   TIMESTAMPTZ,            -- NULL: still down
    PRIMARY KEY (server_id, started_at)
);
CREATE INDEX IF NOT EXISTS server_outages_end_idx ON server_outages (ended_at);

-- Server turnover per hosting company (hosts.py). Owner only.
CREATE TABLE IF NOT EXISTS server_tenants (      -- who has each address now
    server_id   BIGINT  PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    since       DATE    NOT NULL,
    last_day    DATE    NOT NULL,
    name        TEXT    NOT NULL,
    map         TEXT,
    slots       INTEGER,
    perspective TEXT,
    mods        BIGINT[],                        -- NULL: not read
    reset       BOOLEAN NOT NULL DEFAULT false   -- a host's default name is showing now
);
CREATE TABLE IF NOT EXISTS server_handovers (
    server_id BIGINT  NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    date      DATE    NOT NULL,
    kind      TEXT    NOT NULL,                  -- resold / renamed (too little else changed)
    old_name  TEXT    NOT NULL,
    new_name  TEXT    NOT NULL,
    evidence  TEXT[]  NOT NULL,
    gap_days  INTEGER NOT NULL,                  -- days since the old tenant was last seen
    PRIMARY KEY (server_id, date)
);
CREATE TABLE IF NOT EXISTS host_daily (
    date         DATE    NOT NULL,
    host         TEXT    NOT NULL,
    kind         TEXT    NOT NULL,               -- game_host / datacentre / other
    servers      INTEGER NOT NULL,
    with_players INTEGER NOT NULL,
    new          INTEGER NOT NULL,
    gone         INTEGER,                        -- NULL: too early to say
    resold       INTEGER NOT NULL,
    renamed      INTEGER NOT NULL,
    moved_in     INTEGER NOT NULL,
    moved_out    INTEGER NOT NULL,
    moved_within INTEGER NOT NULL,
    PRIMARY KEY (date, host)
);

-- Rust: what servers publish in their rules (rust_details.py). Performance is one row per server per day.
CREATE TABLE IF NOT EXISTS rust_details (
    server_id    BIGINT PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    changed_at   TIMESTAMPTZ NOT NULL,
    description  TEXT,
    website      TEXT,                   -- http(s) only; a host's default site is left out
    discord      TEXT,
    header_image TEXT,
    logo_image   TEXT,
    map_url      TEXT,                   -- the map's page, usually rustmaps.com
    world_size   INTEGER,
    world_seed   BIGINT,
    wipe_id      TEXT,
    mode_name    TEXT,
    pve          BOOLEAN
);
CREATE TABLE IF NOT EXISTS rust_performance (
    server_id     BIGINT   NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    date          DATE     NOT NULL,     -- UTC
    checks        SMALLINT NOT NULL,
    fps_min       SMALLINT NOT NULL,     -- owners cap it: compare a server with itself only
    fps_max       SMALLINT NOT NULL,
    fps_sum       INTEGER  NOT NULL,
    entities_max  INTEGER,
    memory_max_mb INTEGER,
    uptime_s      INTEGER,               -- at the last check; steps of 15 minutes
    last_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (server_id, date)
);

-- Versions running at each regular check: visible servers that answered (updates.py). Kept for good.
CREATE TABLE IF NOT EXISTS version_checks (
    checked_at   TIMESTAMPTZ NOT NULL,
    version      TEXT        NOT NULL,           -- '' = not given
    servers      INTEGER     NOT NULL,
    with_players INTEGER     NOT NULL,
    players      INTEGER     NOT NULL,
    PRIMARY KEY (checked_at, version)
);

-- Wipe results (wipes.py). Owner only.
ALTER TABLE server_wipes ADD COLUMN IF NOT EXISTS wiped_at TIMESTAMPTZ;   -- the time, where known (source 'reset': +-1 check)
CREATE TABLE IF NOT EXISTS server_days (         -- 7 Days to Die, ARK: in-game day at the latest check
    server_id  BIGINT      PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    day        INTEGER     NOT NULL,
    changed_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS wipe_results (        -- players around each timed wipe; kept for good
    server_id       BIGINT      NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    wiped_at        TIMESTAMPTZ NOT NULL,
    how             TEXT        NOT NULL,        -- exact / check (within about 2 hours)
    days_since_last REAL,
    before_avg      REAL,                        -- the 72 hours before; NULL: too few checks or another wipe in them
    before_share    REAL,                        -- _share: per million of the game's players at the same checks
    day1_peak       INTEGER,
    day1_avg        REAL,
    day1_share      REAL,
    day2_avg        REAL,
    day2_share      REAL,
    day3_avg        REAL,
    day3_share      REAL,
    day7_avg        REAL,
    day7_share      REAL,
    PRIMARY KEY (server_id, wiped_at)
);

-- Why inflated_count is set: 'queue' (both signs) or 'idle' (Rust: conn_times.idle; trust isn't touched).
ALTER TABLE servers ADD COLUMN IF NOT EXISTS inflated_why TEXT;
UPDATE servers SET inflated_why = 'queue' WHERE inflated_count AND inflated_why IS NULL;

-- Rust: players on the list against how long the server has been up (rust_details.over_uptime). Measured only.
ALTER TABLE rust_performance ADD COLUMN IF NOT EXISTS list_checks      SMALLINT NOT NULL DEFAULT 0;  -- lists compared
ALTER TABLE rust_performance ADD COLUMN IF NOT EXISTS list_players     INTEGER  NOT NULL DEFAULT 0;  -- players on them
ALTER TABLE rust_performance ADD COLUMN IF NOT EXISTS list_over        INTEGER  NOT NULL DEFAULT 0;  -- connected longer than the server has been up
ALTER TABLE rust_performance ADD COLUMN IF NOT EXISTS list_over_checks SMALLINT NOT NULL DEFAULT 0;  -- lists where that is at least half

-- Rust: estimated next wipe (wipe_next.py) and where it comes from: history / schedule / forced.
ALTER TABLE servers        ADD COLUMN IF NOT EXISTS next_wipe_at   TIMESTAMPTZ;
ALTER TABLE servers        ADD COLUMN IF NOT EXISTS next_wipe_from TEXT;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS next_wipe_at   TIMESTAMPTZ;
ALTER TABLE server_current ADD COLUMN IF NOT EXISTS next_wipe_from TEXT;
