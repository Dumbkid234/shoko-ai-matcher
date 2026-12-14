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
| `matcher/groups.py` | **Shoko Groups tab** (Shokofin shows Shoko groups as Jellyfin collections): reads all series, groups and Shoko's AniDB relations (`/api/v3/Series/AniDB/Relations`). Which relations link series comes from your Shoko *Auto Group Series* settings (`GET /api/v3/Settings` -> `AutoGroupSeriesRelationExclusions`, including Shoko's dissimilar-titles token test and Movie/OVA exclusions); without them, continuity links only. Groups follow a Western show/season model: only continuity acts by rule (prequel/sequel/full story/summary, plus side stories that are films/OVAs/specials, which become specials of the show); a side story that is a full TV/web series is treated as a possible spin-off show and left to the AI review, as are allowed taste links (Alternative Version = remakes, settings, characters) are left to the AI review, and excluded links never move anything. Safe fixes: a series alone in an auto-named group whose continuity relatives are all in one collection is moved there (`PATCH /api/v3/Series/{id}/Move/{groupID}`), and a franchise scattered over solo groups is gathered under its earliest entry. Review-only: series in the wrong show (no continuity link inside their group while their prequels/sequels are in another, since Shoko places a new series in the first related group it finds), groups holding several TVDB shows (Western show boundaries: spin-offs, new-lead sequels like Boruto, remakes or mismatches; the strand leaves with its follow-ups if you apply), series related to several collections, strays with no relation to the rest of their group, and collections represented by a film/OVA instead of their first TV series (`PUT /api/v3/Group/{id}` with `PreferredSeriesID`). Custom-named groups are never split; every change can be undone; optional Auto-Sort applies the safe moves after each scheduled scan. **AI Review** sends the cases rules can't settle (crossovers, strays, series linked only by excluded relations, later entries that share a TVDB show with another collection) to the LLM with AniDB relations, AniList relations and each candidate collection's contents; it can also split a strand out of an auto group it shares only through taste links (a remake, or a spin-off with its own seasons, which leave together: `POST /api/v3/Group` with all their series). The model also gets AniList blurbs/genres, SearXNG web snippets when configured, your free-text grouping preferences (setting `group_preferences`) and your past accept/dismiss/undo decisions (`group_feedback`); verdicts are cached per series + layout + preferences (`group_ai`), validated against the candidate list, and shown as Review suggestions (>=75% confidence) that Auto-Sort never applies. Each check stores a nested layout snapshot (`group_layout`) for the Debug Report. |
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
