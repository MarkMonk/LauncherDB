# LauncherDB

A free daily database of DayZ servers and mods, with fake and duplicate servers filtered out.

This is **phase 1**: the scanner and the database. The API, the public stats website and the
trust score come in later phases.

## What runs

| Service | What it does |
| --- | --- |
| `postgres` | PostgreSQL 17. No public port: only reachable inside the Docker network. |
| `scanner` | Full scan once a day (04:07 UTC) and a light player-count check every 2 hours. Also runs a full scan on first start. |
| `backup` | Compressed `pg_dump` every day at 03:30 UTC into `/var/backups/dayz` on the host, kept 14 days. |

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

Steam server list plus one `A2S_INFO` per server. Records Steam's and the server's own player
counts side by side, which phase 2 uses to spot fake servers.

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
docker compose exec postgres psql -U launcherdb     # look at the data
```

```sql
SELECT kind, started_at, finished_at, servers_listed, servers_answered,
       rules_decoded, dzsa_used, mods_fetched, error
FROM scan_runs ORDER BY id DESC LIMIT 10;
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
