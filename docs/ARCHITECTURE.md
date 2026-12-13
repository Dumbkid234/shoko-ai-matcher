# Architecture & internals

Shoko AI Matcher is written entirely in the Python 3 standard library (no third-party pip packages) and organized as a package under `matcher/`.

## Module map

| Module | Responsibility |
|---|---|
| `app.py` | Thin container entrypoint that calls `matcher.web.start_server()`. |
| `entrypoint.sh` | Starts the bundled `ollama serve` (when `OLLAMA_URL` is localhost), auto-pulls `OLLAMA_MODEL`, handles `SIGTERM`/`SIGINT`, and launches `app.py`. |
| `matcher/config.py` | Environment variables, optional IPv4-only DNS shim (`FORCE_IPV4`), thread-safe scan state and progress fields, TTL cache, diagnostic event ring buffer. |
| `matcher/http_pool.py` | Thread-local HTTP/1.1 keep-alive connection pool (`http.client`) with gzip decoding, redirects and stale-socket retry. |
| `matcher/db.py` | SQLite (WAL mode) storage for proposals, `arr_audits`, `ai_tasks`, overrides, `remap_history`, `scan_runs`, `feedback_log`, traces, settings, and the rescan/AVDump logs. |
| `matcher/parser.py` | Anitomy-inspired filename parser: numeric titles like *86* or *Mob Psycho 100*, `S3_-_07`, `2x11`, `v2`, CRC32, dual-audio tags, and junk/extra detection. |
| `matcher/mappings.py` | `MappingIndex`: daily-refreshed `anibridge-mappings` episode-level resolver, with the Kometa `Anime-IDs` fallback and user DB overrides. |
| `matcher/clients.py` | Thread-safe `ScanCache`, slim `ArrIndex`, Shoko v3 API helpers, Jellyfin VRAM estimate, AniList GraphQL, SearXNG and SeaDex lookups. |
| `matcher/audit.py` | Stage 1 grab and stuck-queue guard; Stage 2 parallel all-locations ED2K and duplicate episode/hash audit; atomic 2-phase remapper with undo journal; delete/blocklist/search; LLM task planner. |
| `matcher/engine.py` | Two-pass, folder-grouped matching (Pass 1 deterministic → Pass 2 AI agent), Shoko hash-completion webhook waiter, background scheduler, debug report builder. |
| `matcher/signalr.py` | Stdlib RFC 6455 WebSocket + SignalR JSON client subscribed to Shoko's `/signalr/aggregate` (`FileNotMatched`, `FileMatched`). |
| `matcher/ui.py` | Single-page dark web UI (`#17181F` / `#20222E` / `#4F8BFF`). |
| `matcher/web.py` | `ThreadingHTTPServer`, REST API routes, `/webhook/arr`, `/api/health`, and the 2-minute `queue_watcher_loop`. |

## Matching tiers & safety guardrails

- **Tier 0 (`Override+Arr` / `AniBridge+Arr`):** exact `(tvdb_id, season, episode)` → `(anidb_id, ep_type, ep_nums)` resolution using episode ranges, offsets and ratios, checked against runtime and dual-audio guards.
- **Tier 1 (`IDs+Arr`, `Arr Title`, `IDs+Arr ±1d`, ±8 d streaming):** deterministic local matching, with off-by-one protection for generic or TBA episode titles.
- **Pass 2 (AI agent):** runs the LLM only on files Pass 1 couldn't solve; strips thinking text from the chat history; rejects invented IDs and jumps to past episodes more than 60 days away; unloads the GPU as soon as it's done or when Jellyfin starts transcoding.
- **Atomic remapping:** moves files and subtitle sidecars into `<series>/_remap_tmp/` first, checks for target-slot and disk collisions before moving anything, then moves them to canonical `SxxEyy` names, runs Sonarr `RescanSeries` → `RenameSeries` → Shoko `RemoveMissingFiles`, and records a rollback journal in `remap_history`.
- **AI task planner limits:** can only propose whitelisted actions and never executes on its own. It's hard-blocked from deleting more than 3 files per show, and batch approval only runs non-destructive tasks (`remap_show` and `dismiss_alt_order`).

## Key API endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Web UI |
| `/webhook/arr` | POST | Sonarr & Radarr webhook (Test, Grab, Download/Upgrade) |
| `/api/state?tab=...` | GET | Live UI state, counts, rows, progress and AI tasks |
| `/api/health` | GET | Connectivity and latency check for every service, plus mounts |
| `/api/debug/report` | GET | Telemetry, cache stats, overrides and failure traces (`?download=1` to download) |
| `/api/trace/<file_id>` | GET | Full matching trace for one file (or `/api/trace/failed`) |
| `/api/audit/remap_preview` | GET | Read-only dry-run remap plan (`?series=...` or `?all=1`) |
