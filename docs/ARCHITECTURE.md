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
| `matcher/jobs.py` | Serial background job queue: one worker runs scans, audits, remaps, AI planning and batched SignalR audits in order, de-duplicated by key, with cancel and a recent-results history shown in the UI's Jobs panel. |
| `matcher/telemetry.py` | In-memory runtime stats for the Debug Report: per-service HTTP latency/errors and slowest endpoints, LLM calls by caller (tokens, tokens/s, cold loads), job results by type, VRAM-yield time, event counters, grouped `[WARN]` lines and recent errors with short tracebacks. Also redacts API keys/tokens from everything written to the Docker log and from the report. |
| `matcher/evidence.py` | Facts behind every Arr Guard decision, checked without the AI: real runtime (Shoko MediaInfo) vs the linked Shoko episode and the Sonarr v4 per-episode / Radarr runtime, the original release name (SxxEyy or absolute `- 13`), who made Shoko's link (AniDB hash or this app), and the state of the slot the file belongs in. Fixed rules decide the clear cases (date-only differences, confirmed duplicates, absolute-numbering traps, repeat downloads); anything deleting a file needs two independent wrong-file signals, whatever the AI proposes. The evidence is shown under each AI task and in the Debug Report. |
| `matcher/groups.py` | **Shoko Groups tab** (Shokofin turns each Shoko group into a Jellyfin show). Western show/season model: one story watched in order = one show; films/OVAs/recaps are specials; spin-offs, remakes and crossovers are their own shows. A `Library` pass loads series, groups (`includeEmpty=true`, missing ones fetched by id), AniDB types, the anime-ids TVDB/AniList mapping and AniDB relations filtered by your Shoko *Auto Group Series* settings; relations are bridged through up to two entries you don't own (S2 -> unowned film -> S3), TV/web continuity across different TVDB shows is downgraded to taste (Fate/Zero vs stay night, Boruto), and AniList relations are a second source. Rules act only on hard evidence: safe `move`/`gather`; review `ambiguous`, `misplaced` (nothing ties it to its group, continuity elsewhere), `stray` (auto groups only: named collections may be themed) and `main` (only when a film/special/music video represents the show while a main entry of the same story exists; TVDB S1 preferred; cosmetic). Every suggestion carries evidence for/against. AI review (per case, or a whole show: season/special/separate show/wrong show + representative) gets AniDB/AniList relations, TVDB, AniList blurbs, SearXNG snippets, your preferences, per-collection notes and past accept/dismiss(with reason)/undo decisions; its verdicts are gated (a move needs a real relation or shared TVDB show; a split may not cut through a shared TVDB show) and never auto-applied. House rules: per-collection notes and locks, per-series pins, and hard taste rules (spin-offs / remakes / crossovers separate) that the AI cannot overrule: every link is categorised (continuity, new show, spin-off, remake, crossover) and moves justified only by a ruled-out category are refused; spin-off/remake strands inside a show become rule suggestions without the AI. Learning: moves you make by hand in Shoko are detected between checks (app moves excluded, bulk regroups ignored), recorded as your decisions and pinned; each AI question gets the past decisions most relevant to its series/collections. Sources for the model: Sonarr/Radarr listing (TVDB/TMDB Western view), AniDB + AniList relations with titles of entries you don't own, AniList blurbs, web snippets from trusted anime sites only (cached 30 days). Every change can be undone. |
| `matcher/imgsig.py` | Stdlib-only image fingerprints. JPEG: decodes only each 8x8 luma block's DC coefficient (its average brightness; progressive files stop after the first scan, baseline skips AC codes), PNG: zlib + scanline filters. `compare()` = best Pearson correlation of two 12x18 brightness grids over small crops of either image (borders, trimmed logo bands), plus a colour check on the Cb/Cr block averages at the best crop: a recoloured, greyscale or sepia copy of the same layout is capped below the review threshold. Same artwork ~0.94+, different artwork stays under ~0.45. |
| `matcher/posters.py` | **Posters tab**. For each Shoko series still using its AniDB poster: fingerprints the AniDB poster and every larger candidate (Shoko's TMDB posters via TMDB's w185 thumbnails; on Shoko v6 also the AniList extraLarge cover, which can be uploaded) and keeps only the same artwork: >=0.90 similarity and >=1.5x resolution is applied automatically (Auto-Upgrade), 0.72-0.90 waits for review side by side. Applying sets Shoko's preferred poster (v5: ID+Source, v6: image UID / upload), Shokofin passes it to Jellyfin, and the Jellyfin items carrying that `Shoko Series` id are refreshed. Posters you chose yourself are never touched; undo restores the previous one. Batches of `POSTER_BATCH` (400) series per run, re-checked after 30 days; fingerprints cached per URL. |
| `matcher/anidata.py` | Shared lookups for the Groups doctor: Shoko list paging (`pageSize=0`, falling back to pages of 100), the Kometa anime-ids index (AniDB -> TVDB/TMDB/AniList) and AniList media (relations, blurb, genres) with a 7-day `anilist_cache`. |
| `matcher/verify.py` | **Verify Fixes** (Arr Guard tab): read-only re-check of every show/movie resolved in the last 7 days and every applied remap. Re-runs the ED2K-vs-*Arr comparison on each file as Sonarr/Radarr and Shoko hold it now (without writing audit rows), reports re-download state of deleted slots, and confirms remapped files are at their destinations. Results go into the Debug Report (`fix_verification`). |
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

All POST endpoints except `/webhook/arr` require the header `X-Requested-With: shoko-ai-matcher` (sent by the Web UI), so other websites can't trigger actions from your browser. `/api/state?tab=...&sig=...` returns `rows_unchanged: true` and no rows when the table hasn't changed since the client's last `sig`.


| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Web UI |
| `/webhook/arr` | POST | Sonarr & Radarr webhook (Test, Grab, Download/Upgrade) |
| `/api/state?tab=...` | GET | Live UI state, counts, rows, progress and AI tasks |
| `/api/jobs` | GET | Job queue snapshot: running job, waiting jobs, recent results (also included in `/api/state`) |
| `/job_cancel` | POST | Remove a waiting job from the queue (`key=...`) |
| `/api/health` | GET | Connectivity and latency check for every service, plus mounts |
| `/api/debug/report` | GET | Telemetry, cache stats, overrides and failure traces (`?download=1` to download) |
| `/api/trace/<file_id>` | GET | Full matching trace for one file (or `/api/trace/failed`) |
| `/api/audit/remap_preview` | GET | Read-only dry-run remap plan (`?series=...` or `?all=1`) |

## Debug Report (`/api/debug/report`, report_version 2)

| Section | What it's for |
|---|---|
| `system_health` | Memory, DB and WAL size, rows per table, threads, mounts, mapping-file ages |
| `config` | Non-secret settings and which services are configured |
| `jobs_queue` | What is running/waiting now and the latest job results |
| `telemetry.http_by_service` / `slowest_endpoints` | Where network time goes and which service errors (status codes, error kinds) |
| `telemetry.llm_by_caller` | Every Ollama call grouped by the function that made it: latency, tokens, tokens/s, cold model loads |
| `telemetry.jobs_by_type` | Run/fail counts and durations per job type, with the last failure message |
| `telemetry.warnings_grouped` / `recent_errors` | Recurring `[WARN]` lines (numbers normalized) and recent exceptions with short tracebacks |
| `telemetry.counters` / `vram_yield` | Webhooks and SignalR events received, queue-watcher results, time paused for Jellyfin |
| `performance`, `proposal_summary`, `arr_audit`, `problem_traces` | Matching quality and Arr Guard state (unchanged from v8.1) |

Telemetry is in memory and resets when the container restarts, so let it run through some real activity (a scan, an audit, a few imports) before exporting. API keys and tokens are redacted from the whole report.
