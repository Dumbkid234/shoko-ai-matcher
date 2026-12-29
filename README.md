# Shoko AI Matcher

An all-in-one, self-hosted **anime library matcher, `*Arr` guard and self-healing sidecar** for **Shoko Server**, **Sonarr**, **Radarr** and **Jellyfin**. It bundles **Ollama + Python 3** (pure standard library, no pip dependencies) with a Shoko-inspired dark web UI.

[![Docker Image](https://img.shields.io/badge/GHCR-shoko--ai--matcher-4F8BFF?logo=docker&logoColor=white)](https://github.com/Dumbkid234/shoko-ai-matcher/pkgs/container/shoko-ai-matcher)
![Python stdlib](https://img.shields.io/badge/Python-3%20stdlib-22C55E)
![Ollama bundled](https://img.shields.io/badge/LLM-Ollama%20bundled-8B5CF6)

---

## Why this exists

AniDB/Shoko, TVDB/Sonarr and TMDB/Radarr often disagree on anime seasons, split cours, `S00` specials, early streaming drops and release-group numbering. Shoko AI Matcher sits alongside Shoko Server and bridges those gaps deterministically first, falling back to a local LLM only for genuinely hard edge cases.

## Key features

- **Episode-level deterministic matching (Pass 1, no GPU)**
  - Uses the daily-updated [`anibridge-mappings`](https://github.com/anibridge/anibridge-mappings) (`mappings.min.json`) for exact episode ranges, offsets and ratios across TVDB, TMDB, IMDb, AniDB, AniList and MAL, with [`Kometa-Team/Anime-IDs`](https://github.com/Kometa-Team/Anime-IDs) as a fallback.
  - Resolves split cours, `S00` specials, `Other` episodes and early streaming drops (±8 days) without waking the GPU.
  - Optional **Auto Tier-1** toggle links clean 98–99% deterministic matches automatically.
  - **Files Sonarr/Radarr don't know yet** (import lag, manual copies): the folder's `[tvdb-…]`/`[tmdb-…]` tag plus the filename's `SxxEyy` go through the same exact ID mappings and are proposed at 90% for your approval, without waking the GPU (172 of 172 correct in a dry replay of the library; never auto-linked, never auto-imports).
- **Local AI agent (Pass 2, bundled Ollama)**
  - Runs a tool-calling agent (`qwen3:8b` by default) with AniList, SearXNG, Shoko MediaInfo and auto-import of missing AniDB series, for obscure specials, double episodes and early streaming releases.
  - When the agent names verified episodes but leaves out their series, the episodes identify it instead of the answer being rejected.
  - Uses the episode title Sonarr writes into the file name: the matching episode is shown even deep in a long series, and an answer whose episode title has nothing in common with the file's is sent back once to be checked (long shows often continue as a separate AniDB series).
  - **Jellyfin VRAM yielding:** pauses and unloads Ollama whenever Jellyfin starts heavy GPU video transcodes.
- **Two-stage `*Arr` Guard (Arr Guard tab)**
  - **Stage 1, pre-rename grab and stuck-queue guard:** inspects Sonarr/Radarr `On Grab` webhooks and polls the queues every 2 minutes to catch impossible future or fresh Blu-rays, mislabeled extras (`NCOP`/`NCED`/`Trailer`), year/episode conflicts and **releases of a different show** *before* import. The same checks run on every imported file using Sonarr's original release and file names, so a wrong grab that Sonarr renamed into the episode it wanted is still caught. The show check compares the release's title with the series' Sonarr alternate titles and every AniDB title from Shoko, weighting words by how rare they are in your library (tested on 5,000 real grabs: no false alarms; 4,998 of 5,000 simulated wrong-show grabs caught). Optional **Auto-Blocklist** for blatant grabs, plus 1-click **Smart Import** for downloads stuck on "Manual Interaction Required".
  - **Stage 2, Shoko ED2K ground-truth audit:** cross-checks already-recognized Shoko files (including duplicate episodes and duplicate hashes) against Sonarr and Radarr, in parallel over pooled HTTP/1.1 keep-alive connections.
  - **Atomic remapper (Preview & Remap, Undo Remap):** fixes swapped or shifted season packs in place with a 2-phase `_remap_tmp/` move and strict collision checks, then runs Sonarr `RescanSeries` + `RenameSeries` and Shoko `RemoveMissingFiles`, and keeps a rollback journal. Sonarr can't move a file to another episode through its API, so after a remap it no longer knows where a moved file came from, and its history points at the slot's previous file. The matcher records each moved file's origin (release name, download, original path, release group) and uses it for every later check and blocklist, so it never blocklists the release of the file that used to sit in that slot. Remaps made before v10.14 are recovered once from Sonarr's import history.
  - **1-click Delete, Blocklist & Search:** deletes the bad or duplicate file, marks its grab as failed via `/api/v3/history/failed/{id}` (which blocklists the release), triggers a fresh search and cleans up Shoko.
  - **AI task planner (Ask AI to Plan Fixes):** uses the LLM plus [SeaDex](https://releases.moe) and SearXNG to propose bounded, human-approved fixes per show.
- **Release Hunter (Arr Guard: Hunt Missing, Auto-Hunt)**
  - Finds releases for monitored episodes and movies Sonarr/Radarr couldn't, and for files below your profile's cutoff, by searching Prowlarr with the AniDB (romaji) title as well as the Sonarr/Radarr title. Anime releases are mostly named in romaji with absolute numbers or come as batches, which Sonarr's own search misses.
  - A result is only sent if it names this show (the grab guard's title check), carries the wanted episode (SxxEyy, absolute number, a range or a season pack), and Sonarr/Radarr's own parser maps it to exactly that episode or movie (a dry run of `/api/v3/parse`). It then goes to Sonarr/Radarr's release push, so **your quality profile and custom formats (Recyclarr / TRaSH) still decide**; a release that doesn't fit is rejected there. SeaDex's best releases are offered first, then dual-audio ones, at most 3 per item.
  - **Specials** are searched by their own title (they are released as e.g. *Lupin the IIIrd: Zenigata and the Two Lupins*, not S00E07) and matched by it when the release contains that title; a release matching several specials is a pack and is only sent if Sonarr maps it itself.
  - **Movies** are held to a stricter title test: Radarr's own titles only, most of the movie's distinctive words present, the instalment number (Act 2, Collision 3) matching, and no season/episode/batch markers or subtitle-only packs. OVAs that Radarr lists as separate movies but that only exist as one bundle are left alone.
  - When Sonarr can't read a release's name, or reads it as another series, the release is offered under a clean name (Sonarr's own title + SxxEyy + the original group and quality tags) — but only when the release itself names exactly that one episode; packs and batches are only ever sent under their own name.
  - Releases are pushed under the indexer name Prowlarr synced to Sonarr/Radarr (e.g. `Nyaa.si (Prowlarr)`), so that indexer's settings apply (magnet links, seed ratio, tags). A release sent under a clean name downloads with its original file names, which Sonarr can't place at import; the hunter then imports the download's main video file to exactly the episode it sent it for.
  - Indexer API limits: 20 Prowlarr searches per run (one or two per series cover all its missing episodes), at most every 12 hours, 40 releases per run, and a growing cooldown per item (1, 2, 4, then 8 days when nothing is found; 3 days after a release was sent). Results go to Jobs, the log and the Debug Report.
- **Specials keeper (Arr Guard: Monitor Specials, Auto-Specials)**
  - Monitors the real specials of every monitored show (OVAs, OADs, movies, finales: 20+ minutes or named so) and skips recaps, previews, picture dramas, music videos and other extras, and films Radarr already has (their distinctive title words and numbers must agree, so *Das Finale Part 1* isn't taken for *Part 3*; Radarr's franchise-prefixed names count too, so *Fade to Black* is *Bleach the Movie: Fade to Black*). A special it monitored earlier that turns out to be in Radarr is unmonitored again. Sonarr searches 20 newly monitored specials per run so indexer limits hold; the Release Hunter covers the rest. The hunter also never hunts a special that Radarr already has as a movie.
- **Import fix for specials**
  - Films and OVAs are released under their own title, so Sonarr can grab one for the right special yet refuse to import it ("Unable to parse file"). The queue watcher imports the main video file to the special it was grabbed for — after checking the release really names that special and no other (Sonarr sometimes grabs *The Enchanted Parade* for the first OVA); when it names another special, it goes there instead, and when unclear it's left for you. Downloads Sonarr can't place at all ("unknown series") are traced through Sonarr's grab record. A film Radarr already has is never imported into Sonarr: its special is unmonitored and the blocked download is left for you to remove.
- **Films live in Radarr**
  - A Sonarr special that is a theatrical film (the mapping lists tie it to an AniDB *Movie* with one TMDB movie id, 45+ minutes, TMDB's title and year agree) is added to Radarr with the root folder and profile your other anime films use, Radarr searches it, and the Sonarr special is unmonitored. OVAs, specials and short films stay in Sonarr. 10 films per run.
  - A film kept twice (a Sonarr special and a Radarr movie, different copies): Sonarr's copy is removed only when Radarr's scores at least as high on your custom formats and isn't a lower resolution (part of Auto-Guard).
- **Queue decisions (automatic, every 2 minutes)**
  - Nothing stays stuck. First the import fixes get their chance: specials and films by their title, Release Hunter pushes by their record, and blocked regular episodes when Sonarr's own reading of every file matches the episodes it grabbed them for, all still empty, and the name isn't a split-cour one (*Part 2 - 10* is episode 23, not 10). All files of a download go in one import.
  - Radarr gets the same treatment: a film it grabbed but won't import ("matched to movie by ID", "unable to parse file") is imported to that movie when the file names it (and its number, for "Border 1" or "Chapter 1"). A pack of numbered films goes in file by file, each to the Radarr movie with that number.
  - The same episodes grabbed twice (parallel searches can each grab one batch) are imported once; extra copies of the same release are removed, also once the first copy is already in. A pack whose episodes are partly filled by other downloads brings in only its still-empty episodes, including ones Sonarr didn't list in the grab when the file is plainly named for them (S02E05) or the release's range covers them (E01-04). A special that arrives split into parts (a film as three files) can never be imported as one special, so it is blocklisted right away and searched again.
  - Before a download Sonarr matched only through its grab history is imported, its own name has to be that show. A name with words none of the series' titles have goes to the AI guard with the show's TVDB seasons in front of it, because TVDB often files a franchise's sequels as later seasons of one show (Star Blazers 2199 S4 is *Rebel 3199*, Saint Seiya S7-8 is *The Lost Canvas*). Only when the guard says it's another show ('Getter Robo Arc' for Getter Robo) is it blocklisted and searched again; while the GPU is busy nothing is decided.
  - Downloads from private trackers with a minimum seeding time (`SEED_PROTECT_TRACKERS`, default TorrentLeech and BakaBT) are never deleted from the download client by any of this: they're only taken out of Sonarr/Radarr's queue and keep seeding.
  - The AI download guard keeps **lessons**: past calls it got wrong (or patterns it must know, like a sequel's name adding a word to the show's title, or a Japanese-only release never fitting a dub-only profile), each with the reason. The lessons closest to a case go into its prompt, and a release for a show a lesson names is always checked, even when the titles look alike. So is a release whose show name has words the target's title doesn't (a sequel, remake or film of the franchise, or just the romaji name — the model tells which), and when a release names its episode, the model is told whether that title matches the target episode's.
  - TVDB often keeps a franchise's sequels as later seasons of one show (Saint Seiya S9-S10 = *Omega*, Getter Robo S4 = *Arc*), while AniDB/TMDB list them apart. When the Sonarr slot aired the same day as Shoko's episode, or its title carries the sequel's name ('Omega: ...'), the different TMDB show is expected and not flagged. Files named as opening/ending videos, previews or trailers (NCOP2, OP1, PV) are never imported as specials.
  - Episode order: TVDB often offers more than one order for a show (Aired, DVD, Absolute), and Sonarr v5 can switch between them. The Arr Guard planner sees the orders a show has and can propose **Switch Episode Order** when the files consistently follow another order; it is never applied automatically, only when you approve it, then Sonarr renumbers and re-reads the show.
  - Matching keeps its deterministic tiers when a warning is explained: Sonarr's own scene mapping (TVDB moved an episode into Specials), a Sonarr library name in a Radarr file's history, an 'E00' number. A file's length comes from its frame count when the container header is broken. A file 2x+ an episode's length for an episode that already has a file (an omnibus/recap or a film) is no match, not a duplicate link.
  - A file Shoko's hash identifies as an opening/ending video or a trailer is reported as such in Arr Guard, never as 'belongs in' another episode slot. A pending match held back because its episode already had a file is matched again once that other file is gone.
  - Packs Sonarr can't read: a sequel's pack named by its own title ('Space Battleship Yamato 2205 E05', grabbed for Star Blazers 2199 S3) goes in by the files' episode numbers within the grabbed season; a season pack grabbed for its OVA imports the one file named for it; specials named alike ('Hi-Evolution 1/2/3') are told apart by the release's number; a dead entry Sonarr can't name is traced by its grab record and cleared.
  - v10.37: Smart Import only imports onto the episodes the download was grabbed for, never puts a special onto a regular episode, and never overwrites an existing file when the grab is unknown. A file that belongs in an empty slot of the same show is moved there (remap), not deleted. A hash that points to a different show aired years apart counts as a second wrong-file signal. 'Gantz:O' is recognised as Radarr's 'GANTZ:O'. A grab-guard verdict at 95%+ backed by the episode title is treated as blatant.
  - v10.38: Pending proposals are decided again once whenever the matching logic changes, so files waiting on an older version's guess get the current rules. A planned delete whose file is already gone just closes its alert. A TV season pack grabbed for a film-length special with the same name (8 numbered episodes for a 103-min compilation) is removed and blocklisted.
  - v10.39: fixes v10.38's scan, which stopped when saving the new 'logic version' setting.
  - v10.40: Arr Guard closes a file alert by itself once the file is gone. A grab for a special that has the show's own name (Gantz S00E02 'Gantz', the 2011 film) is refused when the release doesn't name the special's year, because a release named just 'Gantz' is the show.
  - v10.41: web search through SearXNG asks the engines that work first (`SEARXNG_ENGINES`, default `bing,yahoo`) and falls back to SearXNG's defaults; broken redirect links are skipped, and an empty search is logged.
  - v10.42: direct anime data before web search. manami-project's anime-offline-database (~41,500 anime with AniDB/MAL/AniList/Kitsu ids, type, episode count and length; refreshed weekly into the local database) answers title lookups without SearXNG and is a tool for the AI agent and Arr Guard planner. The agent is shown same-show entries whose episode length fits the file, so recap/omnibus/film cuts land on the right AniDB entry (Summer Pockets Omnibus 01-04 -> Summer Pockets Movie, AniDB 19596). Kitsu's episode lists are a second opinion on episode titles. MyAnimeList relations fall back to the offline database while Jikan's public API is unreachable. Optional `TMDB_API_KEY` adds TMDB's episode groups (DVD/absolute/story-arc orders) to the planner's episode-order check.
  - v10.43: a release that names its own season in words ('Regenesis 2nd Season') grabbed for another season the show also has is a wrong grab. Queued grabs are never dismissed as 'alternate order', and a plan that says the files are another show can't dismiss them either; a fixed-rule verdict reopens such a dismissal. Radarr downloads that lost track of their movie are traced by Radarr's grab record, so the import fix and Arr Guard see them.
  - v10.44: `LLM_OPENAI_URL` sends every AI call to an OpenAI-compatible server such as llama.cpp's `llama-server`, translating tool calls, JSON formats and thinking on/off; Ollama answers automatically while that server is down. Made for mixture-of-experts models split across GPU and CPU: Qwen3.6-35B-A3B in ~3.3 GB VRAM matched 24/24 test files blind (qwen3:8b: 15/24) at ~39 s per file.
  - v10.45: llama.cpp's CUDA server is bundled in the image (pinned build, next to Ollama). Set `LLAMA_MODEL` to a GGUF file in `/models` (optionally `LLAMA_MODEL_URL` to download it, resumable) and the container starts it, restarts it if it stops, and points the matcher at it; Ollama stays the fallback. With it, the grouping AI's 'Reasoning model' switch turns that model's thinking on instead of downloading a second model.
  - v10.46: the container waits (up to 3 min) for the bundled llama.cpp server to finish loading before starting the matcher, and while a local server is unavailable Ollama answers for 1 minute instead of 5.
  - v10.47: a theatrical film grabbed for a Sonarr special that Radarr doesn't have is added to Radarr and imported there (the special is unmonitored). Release-name checks know the offline database's synonyms ('Youkoso Japari Park'). Radarr downloads whose files are gone are cleared without blocklisting. The grab guard reads S00 as Specials and passes a release carrying the special's own title. A release naming its season in words isn't treated as absolute numbering, so its wrong copies are deleted and re-searched instead of unmonitored.
  - v10.48: the 2-minute queue watcher keeps fixing stuck downloads while a library scan runs (it only waits for Arr Guard's own jobs). Pending proposals are re-decided only when the file-matching logic changes, not on every release.
  - v10.49: a release numbered one past the season's last episode grabbed for the matching special (episode N+k of an N-episode season is TVDB's S00E0k: 'Momentary Lily - 14', 'Code Realize - 13 (Special)', a Blu-ray 'S01E13' of a 12-episode season) is neither flagged nor left for review: it is imported as that special. Regular-episode downloads Sonarr lost the series of are traced by the grab record and imported.
  - v10.50: a release naming a film cut ('Burn the Witch {Movie Version}') is the show's only film-length special even when that special carries just the show's name. A special pack grabbed again for a special it already delivered (same release in Sonarr's history, or same group and quality) is dropped as a second copy.
  - v10.51: delete-and-unmonitor now unmonitors before marking the grab failed, so Sonarr's automatic redownload can't grab the same wrong release again. The 'episode N+k = special k' rule only applies past the show's last season (Moriarty's S02 continues S01's numbering).
  - v10.52: delete-and-unmonitor no longer marks the grab failed: Sonarr's 'redownload failed' search ignores monitoring and found the same release on another indexer. Unmonitoring alone keeps it from being searched again.
  - v10.53: a 'Complete Movie' that TVDB splits into episodes, plus its film cut in Specials, is no longer reported as two slots holding the same episode (Burn the Witch S01E01-03 + S00E02).
  - v10.54: a file linked to its own episode in full and to a fraction of a compilation movie (Psycho-Pass 'First Inspector' parts, Legend of the Galactic Heroes: Die Neue These episodes inside 'Movie 1') is judged by its own episode only: no more 'wrong duplicate' or 'two slots hold the same episode' alerts proposing to delete real episodes.
  - v10.55: a duplicate proposal (the episode already has a file) now says which copy to keep, by audio, then resolution/source, then size, and where the other copy is, so the worse one can be deleted and its Sonarr slot unmonitored (e.g. the same OVAs in two Sonarr series).
  - v10.56: duplicate resolver (`matcher/dupres.py`). A new file proposed for an episode that already has a file keeps the better copy (audio, then resolution/source, then size): the new one is linked if it wins, and the other is deleted in Sonarr with its slot unmonitored so it isn't downloaded again. Auto-Guard does this by itself when the match is proven (the existing copy is linked by AniDB's hash, the new file's Sonarr slot carries the same episode title, both copies are Sonarr files); otherwise the pending row offers 'Resolve Duplicate'.
  - v10.57: 'Keep Better Copy in Right Slot': a file that belongs in a slot already holding that episode keeps the better copy there (the worse one is deleted; a better misplaced copy is remapped into place), and the special slot it sat in stays monitored. Automatic at 92% when Shoko's hash proves both copies, 85% for approval when the occupant isn't known to Shoko. Grabs for a special through an absolute number a regular episode also has ('Hachimitsu to Clover II - 12' for S00E01 'Chapter L') are refused. Auto-Guard removes the Sonarr copy of a cross-app duplicate when Radarr's copy is at least as good (films live in Radarr).
  - v10.58: 'Keep Better Copy' runs on its own when a hash-proven copy replaces a worse one in its right slot (what any Sonarr upgrade does), and when the copy to drop is the same release group's as the one kept; it still asks when it would keep a copy Shoko never verified from another group. A special grabbed only through a shared absolute number is blocklisted without an automatic re-search, since every release with that number collides again. Evidence names the file already in the target slot.
  - v10.59: the absolute-number special check also runs on Sonarr's grab webhook, so a small file is stopped before it imports, not only at the next queue scan.
  - v10.60: duplicates are ranked by the file's real audio tracks (Shoko MediaInfo) when a name doesn't say, so a BD remux in a folder named without [JA] no longer loses to a smaller encode. A duplicate whose other copy is the film in Radarr, or a copy you placed yourself outside Sonarr/Radarr, keeps that copy when it is at least as good: Sonarr's extra copy is deleted and its slot unmonitored, automatically when Shoko's hash proves the match.
  - v10.61: a film-length Sonarr special the mapping lists can't place is recognised as already owned when Shoko holds a file for an episode of the same show that aired within 3 days and runs within 10 minutes of it; the special is unmonitored instead of downloaded again (Gundam Reconguista in G Movies II-V, hand-added remuxes).
  - v10.62: the films-per-run limit counts only films added to Radarr; specials already in Radarr or in your library don't use it up, and the message says which was which.
  - v10.63: 'Any version' for missing episodes: one Sonarr season search per season, emptiest shows first, takes the best release that is only short of your profile's minimum score (never a penalised format like AV1) or somewhat under Sonarr's minimum size; a season pack when half the season is missing, else single episodes; for one-season shows, a complete pack Sonarr can't number is assigned to the whole season. The release must name the show (no other year, no multi-show bundles). Sonarr upgrades it later. The Release Hunter runs every 6 h with 12 next-best searches. Fixed: the main profiles (Sonarr and Radarr) were treated as language-only, which kept every next-best fallback off. Duplicate copies the audit marks as extra are all deleted together and their slots unmonitored, so they don't download again. Plans whose alerts are all resolved are closed.
  - v10.64: Auto-Guard also removes the extra copy when two slots hold the same episode and AniDB's hash links both files to it (the same video twice: nothing is lost, the emptied slot is unmonitored).
  - v10.65: 'Any version' skips disc images and anything heavier than a remux per minute (a 108 GB Blu-ray disc for twelve 4-minute episodes), checks the grab guard's rules before grabbing, and takes an unnumbered complete pack only when its name is exactly the show ('Hello World and Another World' is not Another World). Parser: '25.1280x720' no longer reads as audio '5.1' (One Outs 25 was taken for episode 2). A special refused for a name it shares with its show is blocklisted without an automatic re-search (Pokémon: The Arceus Chronicles was refused three times in a row).
  - v10.66: a download that is blocked at import AND flagged by the grab guard is decided after 2 h (removed, blocklisted, searched again) instead of waiting the usual 72 h.
  - v10.67: Auto-Guard works through Shoko's Release Management and Duplicate Files lists. A file Shoko calls redundant that is really another cut (a film next to its TV parts, a film AniDB ties to several episodes) is marked a variation in Shoko so it is never auto-deleted; a real second copy in Sonarr is deleted there and its slot unmonitored when Shoko's hash proves it and the kept copy ranks at least as high; the same file at two locations loses Sonarr's location when the other is your own folder or Radarr's film.
  - v10.68: a download Sonarr refuses only as a 'Sample', for a short-form show or one without a runtime on record, is imported when every video file is 50 MB or more and Sonarr reads it as the episodes it was grabbed for (a real 3.5-minute episode of Irresponsible Galaxy Tylor (2017) looked like a sample).
  - v10.69: a word like 'Interview' or 'Preview' in a release is no sign of an extra when it is in the episode's own title (Rock Lee S01E50 'Lady Tsunade's Marriage Interview'). The same file in two Sonarr slots stays in the slot that is its episode (by the series name when AniDB calls it just 'OVA', else by runtime) and is removed from the other, which stays monitored.
  - v10.70: Shoko duplicates: a whole second release of a show (more than 3 copies) is never bulk-deleted, it is left for you; a file already removed at delete time counts as done.
  - v10.71: the Release Hunter starts as soon as it is due (every 6 h), checked by the 2-minute queue watcher, instead of waiting for the next scan tick.
  - v10.72: the daily AI review of Shoko groups stops after 15 minutes (the rest continues next run), so it can't hold the one-at-a-time job queue for an hour and keep the Release Hunter and Auto-Guard waiting.
  - v10.73: 'Any version' refuses a release that is another anime for the season being filled (the offline database and the mapping lists: 'Souten no Ken Re-Genesis S01' is Fist of the Blue Sky's season 2, not season 1), an unnumbered pack your profile scores below zero (AV1), and 'S1 and S2' bundles. A blocked pack whose files are named 'NN Episode Title' is imported by title and number, across seasons (Tenchi Muyo! Ryo-Ohki S1+S2); '07.5' specials are left out.
  - v10.74: one file Sonarr calls a 'Sample' no longer blocks the rest of a pack from importing; that file alone is left out.
  - v10.75: blocked packs import more of themselves: openings, endings and promos (NCOP, NCED, 'BD Box CM/PV') are left out; a refusal that belongs to one file ('already imported', 'sample') only leaves that file out; files Sonarr couldn't read ('Macross II - 01v2 (BDRip ...)') are numbered from their own episode number; and a release name Sonarr half-reads is cut at its first bracket before deciding it is the show.
  - v10.76: files that came from one of your own folders (adopted into Sonarr/Radarr, or imported by hand: the import record says they were dropped from inside the library) are never deleted automatically by Auto-Guard or the duplicate resolvers; they are left for you.
  - v10.77: new '18+ Tags' tab. Suggests your Shoko '18+' user tag (used by Jellyfin parental controls through Shokofin) for shows whose main draw is fan service or sexual content, by your own line: the rest of franchises you tagged, and shows near the line (AniDB ecchi/nudity/sex weights) judged by the model against your quiz answers and every approve/reject since. Comedies, romances, action and dark dramas with sexual content stay untagged. Nothing is tagged until you click Tag 18+; Undo takes it off. Runs weekly by itself (15 min of model time), longer when you click Find Suggestions.
  - v10.78: a pack named by episode titles only ('01 Ryoko Resurrected') no longer counts as 'another show' when the title is the slot's own episode; a downloaded file is no longer doubted because TVDB dates the episode in the future (early streaming drops). Finished downloads Sonarr lost track of (dropped from the queue, never imported or failed) are imported when Sonarr reads every file as still-empty episodes of the grabbed series.
  - v11.0.9: posters: a TMDB page Shoko only guessed (a Naruto film for VOTOMS, Zeta for Gundam UC) no longer supplies posters, and suggestions are looked at by the vision model before they are made. Groups: a lone pilot or special stays with its show, entries without files get no suggestions.
  - v11.0.8: queue: spare copies of episodes you have leave the list after 12 hours instead of 48; a download whose files are another show is replaced after an hour. Guard: a release named for a film you have is refused for a special.
  - v11.0.7: review list: a group's shorthand ('anihls-yow') no longer makes a sure match wait; a show's other names come from the offline database until Shoko has it ('Asu no Yoichi!' is Samurai Harem); films AniDB lists by their stories (Neo Tokyo), specials in one file instead of two parts, and specials that are an anime of their own (Magi: Sinbad no Bouken) are matched. Guard: a special that is really a film or special you already have is removed.
  - v11.0.6: matching: a show whose name is one word and a letter ('Level E') needs the whole name, not only 'Level'; 'Greed Island Final' is not 'Greed Island'; files named '_Ep03v2_' in a pack Sonarr can't read are numbered.
  - v11.0.5: subtitles: downloads Sonarr found by itself are checked too when their only subtitles are in another language, and a release set known to have none needs more proof than two lines read off the picture; an English text track labelled as another language counts. Guard: 'Season 1' behind a season's own title ('Hunter x Hunter: Greed Island Season 1' is season 3) is no conflict.
  - v11.0.4: guard: packs of the other show with the same name are refused too, and so is a release that carries that show's episode title (Berserk 1997 'The Band of the Hawk' for the 2016 show); recent downloads that got in that way are removed and searched again. Imports: Usenet posts named '<pack> [1+9] - <file>'.
  - v11.0.3: guard: a release of the other show with the same name (Hunter x Hunter 2011 for 1999) is refused at once.
  - v11.0.2: imports: packs of a show whose name ends in a number ('Golgo 13 - 05').
  - v11.0.1: queue: a lost torrent really leaves Sonarr's queue.
  - v11.0: queue: downloads Sonarr lost the series of (stuck at 'importing') are named by their grab records, then cleared or replaced. New numbering: 11.x for features, 11.x.y for fixes.
  - v10.205: queue: a pack whose files are all imported leaves Sonarr's queue, even if it was sent for more episodes than it has.
  - v10.204: groups: an entry goes with the show it continues or is named after; a brand (Macross) is several shows.
  - v10.203: files of a specials pack numbered 'E02' or ending in Roman figures are told apart.
  - v10.202: a file proved to be another anime is not fetched again; a special named by its whole title is right whatever number the release has.
  - v10.201: the same with a pack that also holds openings and menus.
  - v10.200: a SeaDex upgrade whose files don't name their group is imported, not left waiting.
  - v10.199: an extra from a disc's bonus folder never stays in an OVA's place.
  - v10.198: once a day, files on disk that Shoko doesn't list are found and scanned again.
  - v10.197: fan and AI dubs are never taken.
  - v10.196: a release named with two of a show's own titles is that show, whatever year it says.
  - v10.195: Chinese web releases (iQIYI, HDSWEB, CHDWEB) are not taken: no English subtitles; a show just added is searched first.
  - v10.194: a special turned off because you have it elsewhere is not turned on again by the specials step.
  - v10.193: 'Season 1' at the end of a release name is a season, never episode 1; files of a specials pack are told apart by a number in brackets, Roman figures or the episode's title.
  - v10.192: a pause for Jellyfin's transcodes ends as soon as the llama.cpp server is back, not only when the transcode is over.
  - v10.191: files numbered in Japanese in a pack are placed; camera recordings and programs (.exe) posing as episodes are never grabbed.
  - v10.190: a whole season named after the OVA's year ('Kill Me Baby 2013') and a release that says 'S1' are not the OVA; an episode number further back in a name counts.
  - v10.189: missing specials no mapping list knows are tied to their AniDB entry by episode count, dates and title, so they are searched under their own names, films among them go to Radarr and copies you have are noticed; films too short for Radarr are searched as specials. Release names with a 'Season 1' or 'S01' put in by Prowlarr, a year in front or behind, or the show's other name in brackets are read.
  - v10.188: a download whose subtitles couldn't be judged goes too when three other episodes of the same release had none.
  - v10.187: the Arr Guard knows those seasons too: a file AniDB's hash proves to be 'Getter Robo G' 5 belongs in Getter Robo season 2 and is no longer taken for another show's.
  - v10.186: a season no mapping list knows gets its own title from the AniDB entry with the same number of episodes and first day ('Getter Robo G' is Getter Robo season 2); a 'Season 1' pack under such a title is the whole season.
  - v10.185: which shows were already asked for during a freeleech is saved, so the next hunt goes on where the last one stopped.
  - v10.184: when a tracker set to 'freeleech only' in Prowlarr goes freeleech site-wide, every show and film it holds something for is searched again at once.
  - v10.183: Jellyfin seasons that kept another season's name and poster after Shokofin renumbered them (a film added in the middle of a group) are found and read in again.
  - v10.182: a season's, stage's or volume's name printed on a poster refuses it, also when the model calls it the title.
  - v10.181: a show's own posters count as proven for the entry that is most of it, when another entry only has a stray season there.
  - v10.180: every poster is looked at before it is used: the AI model compares it with the show's official cover (another show, one story arc, a disc cover, an advert or a side character is refused). A poster of one arc is no longer proof for a long show, and posters voted down on TMDB come last.
  - v10.179: llama.cpp never gets more threads than the container has.
  - v10.178: a vision file (mmproj*.gguf) beside the llama.cpp model is loaded with it, on the processor.
  - v10.177: a special's title and a file's title that share only the show's name no longer count as the same title when they aired half a year or more apart and AniDB's mapping points to another slot.
  - v10.176: starting a hunt by hand also works while a scheduled one is waiting (that one skipped itself when a hunt ran less than 4 hours ago).
  - v10.175: OVA files numbered beyond their entry are no longer placed by counting on from the season (wrong both times); the download is replaced instead.
  - v10.174: poster comparison is about four times faster with the same results, previews are downloaded several at a time, and the poster job works in turns of 20 minutes so searches and checks aren't held up.
  - v10.173: shows with missing episodes get four of every five searches (upgrades took more than half); a hunt's steps are one list with timings; Sonarr/Radarr calls used all over the app live in arrs.py; poster fingerprints are stored compressed (a 740 MB database becomes about 200 MB); caches drop what has run out; a download whose files can't be told apart is replaced after an hour, 'OAD 1' is no longer taken for a one-episode OVA, and a release found without subtitles isn't taken again under the same name with 'mkv' behind it.
  - v10.172: specials found under their own name are recognised in the queue when a torrent shows another name, no longer questioned by the grab guard for being 'a spin-off', and picture dramas in the same download don't stop the import.
  - v10.171: missing specials you already have, as a regular episode TheTVDB lists twice (Hellsing Ultimate) or under their own anime's name, are recognised before a hunt instead of being downloaded and removed again.
  - v10.170: the 'numbered episode of another series' rule compares every word of the special's title.
  - v10.169: a special's own name is only its own when no other entry of the show uses it, '(TV)' included; a numbered episode of another series is never a special; when a release's number and title name two different specials, the title counts.
  - v10.168: specials that are an anime of their own (OVAs TheTVDB files under another name) are searched by their own AniDB titles, as packs or one by one, and imported by their own numbers; ones you already have are recognised. A special refused only for a score below the minimum is taken when nothing better exists. Every special gets its turn to be searched by name.
  - v10.167: rules checked against 18,279 releases in the library: 'French' in an episode title, MULTi from English groups, posts named '.mkv.001', a release that carries the right year or a season's own title are no longer refused; subtitles in another language only don't count as subtitles.
  - v10.166: protected shows: files are never upgraded, replaced or removed; every automatic delete passes one last check; AI upscales are never taken.
  - v10.165: the direct route tries another copy of an episode the next day when the first was incomplete.
  - v10.164: a release under the season's own title is never put to the AI as a possible other show.
  - v10.163: episodes only Prowlarr finds ('Kinnikuman 027') are matched by number and sent through a helper quality profile without a minimum score; your own profiles stay as they are. A keep list for files that stay beside another copy.
  - v10.162: a season released under a title of its own, counted from 1, fills that season (Kinnikuman S02 is 'Scramble for the Throne').
  - v10.161: a special's title alone isn't enough when another work's name or year stands with it (Kizuna for Brynhildr).
  - v10.160: a misplaced file is moved before anything else of its show is judged; files the model gave no answer for are tried again after an hour; a download without sound is replaced at once.
  - v10.159: a whole-show pack cut into seasons of its own is numbered by its order (Saint Seiya 001-114); a file that was taken out as a wrong episode is not imported again from the same download.
  - v10.158: library files without subtitles can be replaced safely: the old copy is held until the new one is in and its subtitles are confirmed, otherwise it is put back.
  - v10.157: Japanese audio needs subtitles: a new download without a subtitle track, a subtitle file or English text in the picture is removed, its release set remembered and the episode searched again. Your own files are never touched.
  - v10.156: a release set without any subtitles is remembered and never taken again (Wingman, Kinnikuman).
  - v10.155: the last-resort searches remember broken releases too (Mob Psycho's Reigen special was sent five times).
  - v10.154: What's Missing page: every missing episode, special and film with the cause and the next step.
  - v10.153: before searching, files already in a show's folder that Sonarr doesn't know fill its missing episodes (Kodocha, Kamichu!); one episode sent in several sizes imports the best (Galaxy Tylor); a pack's '00' extra no longer blocks its episodes (Crystania).
  - v10.152: fixes v10.151, whose old-show step and poster previews stopped at an unknown setting; previews show 30 different series.
  - v10.151: the best poster for every season and film, whatever artwork AniDB shows: TMDB and (with FANART_API_KEY) fanart.tv, whole shows at once, clean ones first, at least 1000x1400. A season's poster has to be proven: listed for a season that is only that entry, or the same picture as its own AniDB/AniList/Kitsu cover. 30 previews first; "Use New Posters Everywhere" on the Posters tab starts it.
  - v10.150: old shows: releases named by any AniDB title, without a quality or a known episode length, from low-ranked groups, whole-show packs and packs of a stretch of a season now fill missing episodes (only those are imported); only the episodes a release holds count as sent, and what hasn't arrived after 12 hours is looked for again; twice the searches per run.
  - v10.149: the 1 of "5.1" audio no longer counts as "Part 1"; a broken release is remembered however its name is punctuated; a download without any quality in its name imports with the one Sonarr reads off the video; no pointless re-search for specials with an absolute number.
  - v10.148: the AI grab check knows every title and release year of the target, and isn't asked when they prove the match; TMDB's second entry of a film is no wrong film.
  - v10.147: the same for Radarr's webhook, which sends films without their dates.
  - v10.146: a film's earlier release year counts as its year too (Robot Carnival: 1987, listed as 1991).
  - v10.145: a web release of a film that Sonarr grabbed as a special can be handed to Radarr (it refused Sonarr's quality).
  - v10.144: a film kept in Sonarr and Radarr is only a duplicate when both files run the same length, and "The Motion Picture" no longer makes two titles alike; a wrong file in a special's slot that came by its absolute number is no longer fetched again; blocked films without any quality in their name import; a single video file is never "BR-DISK".
  - v10.143: code review of v10.134-v10.142: a short "film" is only deleted when its name says it is an episode or extra; new empty folders are left alone for a day; a special isn't placed by its length when the dates disagree; releases Radarr knows as another film are never forced; every failed release is remembered for 60 days; a failed AniDB refresh is tried again after an hour.
  - v10.142: a downloaded "film" far shorter than the film (one episode of an OVA pack) moves to its own Sonarr special or is deleted, and the film is looked for again.
  - v10.141: files nothing was found for are tried again once a day.
  - v10.140: Radarr's own search results count only for the film Radarr maps them to.
  - v10.139: a new weekly episode Shoko doesn't know yet makes it read the show's AniDB page again; a film the Hunter sent is imported even when the torrent inside has another name; each film is searched once in Radarr instead of twice.
  - v10.138: a numbered PV that carries the special's own title is the special, not a trailer; films have next-best searches of their own (the shows used them all up first).
  - v10.137: torrents whose link Prowlarr puts in the magnet field are really downloaded; a downloaded special that its own Sonarr series already has is removed and unmonitored; a film that is a short OVA series complete in Sonarr isn't hunted; specials whose name carries only a resolution are imported.
  - v10.136: films whose release name Radarr can't read are sent under one it can ('Title (Year) 1080p BluRay-Group'), after stricter checks; a release whose download failed isn't sent again; a special that is an episode of its own Sonarr series is recognised by that series' name; a release of several specials is imported file by file; 'Movie.2.The' counts as number 2; adopted BDRemux files keep their remux quality; folders emptied by adopting are removed at maintenance.
  - v10.135: hand-added files whose special isn't in the mapping lists go to the Sonarr slot their own S00Exx number, title or air date prove; hand-added folders in the film library are adopted into Radarr too; the better of two copies gets the slot.
  - v10.134: specials are judged by their description too, not only their title, so cast interviews, promotion and live-action films are neither monitored nor hunted; a special Radarr has under '<show>: <title>' is recognised ('Resurrection 'F''); before the model is asked about a special, the show's AniDB entries are read again, since Shoko's copy can be older than the special; AniDB's unnamed specials match by day and length (waits for approval).
  - v10.133: the next-best film search (Radarr's own) gets the same checks as the Hunter's, without trusting the year in the name: Radarr's results carry the film's year even when the release has none, which let the Future Boy Conan series through as the film.
  - v10.132: films can be sent to Radarr at all: it takes the IMDb id as a number and had refused every release with HTTP 400, and that one error also ended the film search of each run. One refused release no longer stops the titles after it. A release whose brackets name another anime is that anime ('Saint Seiya - S03E01 ... (Saint Seiya: Knights of the Zodiac ...)' is the remake), and a film-length special that shares its title with a TV arc (Demon Slayer's Hashira Geiko-hen) only takes releases that say they are the film. Films also skip cinema recordings, sets of shorts/specials/OVAs, and releases whose name is mostly another title ('The Tunnel to Summer' for 'The Summer').
  - v10.131: posters: when TMDB and AniList have no larger copy of the artwork, Kitsu and TheTVDB are tried and the cover is uploaded to Shoko. When nobody has a larger copy, different artwork is suggested for review (never applied by itself): only the entry's own (its TMDB or TheTVDB season, its Kitsu or AniList page, or the show's when the entry is the whole show), and never a picture another season of the series already shows or was offered.
  - v10.130: a special is never matched by a bare number ('One Punch Man S2 - OVA - 03' was sent for S00E02, whose TVDB absolute number is 3); the Arr Guard also finds a special filed under a neighbouring one when another special has exactly its title and air date (One-Punch Man S00E01 held S00E02's episode).
  - v10.129: whole-program review. The Release Hunter keeps a quarter of its searches for films (the shows had used all of them, so no missing Radarr film was ever searched), and a film is no longer taken from the TV series of the same name or a pack of films. A file counts as yours, and is never deleted automatically, unless its import record proves it was a download; a file whose episode can't be looked up isn't deleted; a copy AniDB's hash proves isn't replaced on a title alone; an extra copy is only removed while the other one still exists. Remaps are recorded before they start, roll back completely when a move fails and never overwrite a file, undo included. A request that timed out is not sent twice, API keys don't follow a redirect to another server, one failing step no longer stops the queue watcher's other steps, and the Ollama base image is pinned.
  - v10.128: season packs whose files are only numbered ('Episode 4.mkv') import when they are exactly the season's episodes, also when the name carries a typo or the season's own subtitle ('Gina Eiyuu Densetsu - Die Neue These - Seiran (Season 2)'); an 'OP Collection' video no longer holds up a pack (SPT Layzner). A group whose season numbers proved wrong for a show (DragsterPS's Saint Seiya S02/S03 are 1986 episodes of S01) is skipped for that season and later ones. A TV arc's numbered episode that was grabbed for a film-length special is taken back even when Shoko doesn't know the file.
  - v10.127: a special found by its own title is not grabbed from a numbered episode of the arc it is named for ('Kimetsu no Yaiba Hashira Geiko Hen - 02' is the TV arc's episode 2, not the 'Hashira Geiko-hen' compilation film).
  - v10.126: a special that TVDB files under the main show and AniDB/TMDB keep as their own entry is not 'another show' when the slot's title is the hash's episode title (Link Click S00E28 'The Hour Hand Flees' is 'Mini Link Click S2' on TMDB and was deleted as a wrong show).
  - v10.125: 'any version' fills skip releases already imported into the show (title or CRC), like the main pass (the DragsterPS Saint Seiya S01/S02 packs were grabbed again for S01's gaps). A cleaned-up release name keeps the real group when the parser took the CRC for it ('Netaro-Sword Art Online-...-1DADB9E7' showed group '1DADB9E7').
  - v10.124: a documentary film is not taken for live action ('The Era of Space Battleship Yamato: Choice of 2202').
  - v10.123: live-action films are not collected: a film-length special that AniDB doesn't list and TMDB knows as a film of that year without the Animation or Documentary genre stays off (Lupin III's 1974 'Strange Psychokinetic Strategy').
  - v10.122: a special counts as owned in another Sonarr series of yours also when the titles have the same words in another order ('D'Arby the Gambler' / 'Gambler D'Arby') or the same short whole title ('Justice'): JoJo (2012)'s 1993 OVA specials are in your 'JoJo's Bizarre Adventure' OVA series.
  - v10.121: a one- or two-episode AniDB entry counts as a real OVA only from 5 minutes (not a 2-minute '3DCG' clip); lessons: numbered chibi/skit bonus shorts (Fate/Zero's 'Einzbern Consultation Room', Miss Ueno's 'ScienceTV') are gag shorts even at 10-16 minutes.
  - v10.120: recaps, digests, catch-up specials, compilation films and re-edits are collected like any special (many count as part of the main series); only picture shows, commentaries, cast and staff shows, production diaries, promos, rebroadcast 'late show' versions and gag shorts stay off.
  - v10.119: a slot Sonarr refills with the same wrong episode a third time is unmonitored instead of searched again (every posting of 'Iron-Blooded Orphans - 26' lands in the Urdr-Hunt special, absolute 26 on TVDB). A copy the Arr Guard marked failed only for being in the wrong slot doesn't count as a broken post (its CRC stays usable for the right slot). Lesson: Urdr-Hunt: Path of the Little Challenger is a compilation.
  - v10.118: a second copy that sits in another episode's Sonarr slot is removed with its release blocklisted and that slot kept wanted and searched, not unmonitored ('[SCY] Guilty Crown - 01' kept landing in 'Lost Christmas' and turned the special off; '[HorribleSubs] Iron-Blooded Orphans - 26' did the same to the Urdr-Hunt special). 'Inside look' and 'behind the scenes' specials are extras.
  - v10.117: a 'Wrong Duplicate Episode!' delete re-checks right before it runs that the copy it duplicates is still there (Sword Art Online's 'Recollection' lost both copies within a minute). A special is never matched by an absolute number alone ('Iron-Blooded Orphans - 26' is season 2 episode 1, not the Urdr-Hunt special TVDB numbers 26).
  - v10.116: the specials judge decides at any length (Soul Eater's 25-minute 'Late Show' rebroadcasts), recaps (relight, remix, late show, best of, compilation, re-edit, roundup), sound novels and special programs are skipped by name, and a special under 10 minutes counts only as a real OVA. Specials the app monitored earlier that the judge now calls extras are unmonitored again.
  - v10.115: specials shorter than 20 minutes count unless they are picture shows, commentaries, cast shows, production diaries or gag shorts. An OVA with its own AniDB entry counts at any length (Railgun's 6-minute bathhouse OVA); clips under 5 minutes don't; the rest are sorted by the model per show (one call, verdicts kept, lessons seeded: Much More Railgun and After School Hanako-kun are gag shorts, One-Punch Man's 12-minute specials are OVAs).
  - v10.114: specials monitored in a partly monitored series are no longer taken back: seasons are unmonitored because the copies you have are good enough, not because the rest of the show is unwanted.
  - v10.113: 10-19 minute specials are monitored when they are real OVAs: the title says OVA/OAD, AniDB files them as an episode of their own OVA/ONA/special/film entry, or AniDB has an entry of that name (10+ minute episodes, at most 4) sharing a word with the show (Fullmetal Alchemist: Brotherhood's four OVAs, Guilty Crown: Lost Christmas, Naruto's OVAs); bonus shorts and commentaries stay off. A special whose title puts another series' name before that series' episode title is recognised as owned there ('The Woman Called Fujiko Mine: Ghost Town').
  - v10.112: a group abbreviation must use at least two words of a title ('Side' of 'Saki Episode of Side A' made 'Magia Record ... Side Story' score 1.0 as Saki, and a Magia Record season pack was sent as Saki S01E03). A release of another anime that TVDB files as a later season of the series is not a regular episode of the season wanted ('Saki - The Nationals - 13' is not Saki S01E13). Split usenet parts ('.mkv.001') are no video.
  - v10.111: recent imports that Shoko had not linked yet are checked again on later audits for 3 days: a 26-file pack fell out of the last 50 imports before Shoko linked it, and 16 wrong-show Mazinger files went unseen.
  - v10.110: the Hunter offers higher resolution first, before the newest post ('Given Uragawa no Sonzai - 480p' was sent over its 1080p twin). A special that is an episode of another Sonarr series you have, with a file there, is not hunted (TVDB lists 'Magi: Adventure of Sinbad' as Magi: The Labyrinth of Magic S00E01-18; episodes 9-12 were downloaded again).
  - v10.109: specials are searched by their title without the type word: indexers match every word, and 'Given OVA: Uragawa no Sonzai' is posted as 'Given Uragawa no Sonzai', so only Erai's broken post was ever found.
  - v10.108: when a show's Arr Guard findings mix files that are only in the wrong slot with files proven to be another show, the misplaced ones are moved first and the wrong-show ones removed on the next pass, instead of the model asking for manual review of the lot.
  - v10.107: the Arr Guard plans delete, blocklist and search again for files Shoko's hash proves are another show when Sonarr's import record shows they came from a download, never from your own folder (the model had left the 'Mazinger Edition Z: The Impact!' files as manual review). Misplaced films are still remapped first (Mazinger Z Infinity to S00E04).
  - v10.106: a release named for another anime is recognised by any of that anime's exact names, not only its main title, and the Arr Guard may delete, blocklist and re-search more than 3 files at once when Shoko's hash proves every one belongs to another show: 'Mazinger Edition Z: The Impact!' is Shin Mazinger Shougeki! Z-hen (2009) and 'Mazinger Z Infinity' the 2018 film, not Mazinger Z (1972) episodes. The show name ends at a season tag ('Saint Seiya Omega S02 MULTi').
  - v10.105: the grab guard judges a Hunter grab by its real release name, not the cleaned-up one sent to Sonarr ('[Moxie] Overlord Movie 1 - The Undead King' was judged as 'Overlord - S00E10' and called a mismatch).
  - v10.104: a next-best grab for a special must say it is one (S00E10, OVA, Special, Movie) or name that special: Sonarr mapped 'Hell Girl Three Vessels Ep10' (season 3) onto Hell Girl S00E10.
  - v10.103: a release that failed or was already used in a show is recognised by its CRC too, so the same incomplete usenet post isn't grabbed again under another name (given S00E04 failed twice as two names of one post).
  - v10.102: a pack numbered its own way is imported by its episode titles: the 'Souten No Ken (2006 DVD)' pack puts four episodes last as 'S1'..'S4' and shifts the rest, so its '16 An Undaunted Offering of Flowers' is TVDB's episode 19. When every file's title names one episode, one to one, the titles decide.
  - v10.101: a finished download Sonarr lost track of is looked at again (every 2 h, up to 4 times) instead of once: the first look can come while it's still unpacking.
  - v10.100: 'any version' takes the best copy of a season, not the one that happens to fit: a pack too big for what's left of a run waits for the next run (first in line, without counting as a miss) instead of being skipped for days or swapped for a worse encode Sonarr would never upgrade. The run budget follows the downloads drive: free space minus 400 GB, at most 600 GB a run.
  - v10.99: when a file sits both in your own folder and in a Sonarr slot that is NOT its episode (a wrong grab: 'Gundam-san S00E06' in Mobile Suit Gundam's S00E06), Sonarr's copy is removed, the release blocklisted and the slot kept wanted and searched, instead of unmonitored.
  - v10.98: a one-episode OVA's title is checked against every name of its series: 'Harem Bomber' in a file is AniDB's 'Violence Jack: Harem Bomber-hen' even when Shoko shows 'Violence Jack: Slumking', so the AI's match is no longer capped at 60% for a 'title mismatch'.
  - v10.97: a release already imported into a show (or failed there) is never grabbed again for its 'missing' episodes (the DragsterPS Saint Seiya 'S02' pack, really episodes 16-41, came back for the Asgard season and was cleaned up again); a special matched only by its S00 number must be named for the show itself ('Gundam-san S00E06' is not Mobile Suit Gundam's special 6).
  - v10.96: the grab guard and the Hunter's next-best grabs refuse a release named for another anime of other years ('Saint.Seiya.Omega.S02.MULTi' (2012) for Saint Seiya S02, the 1988 Asgard arc), foreign-only releases and non-video posts; the Hunter's report stays readable after big runs.
  - v10.95: the Hunter searches 3x more per run (60 searches, every 4 h) so every missing episode and special gets its turn within a day or two. A special Sonarr can't number is found by its own title through Sonarr's search and grabbed onto that episode. The best season pack that fits the run's download budget is taken (not the biggest, skipped every run). Never taken: another anime of the franchise for a regular episode ('Getter Robo Arc' for 1974 Getter Robo), subtitle-only usenet posts, disc images, trailers and gag-sub promos.
  - v10.94: every file the app deletes in Sonarr/Radarr is written to a delete log (path, which rule, why), kept 90 days, so a deletion can always be traced.
  - v10.93: a download the client itself marks stalled (Sonarr queue status 'warning') is replaced after 24 h even when Sonarr's own tracked status still says ok.
  - v10.92: a show whose sent download failed is searched first on the next Hunter run.
  - v10.91: early streaming releases matched deterministically at 98%+ (episode number with air date, or a unique episode title) are linked automatically like other Tier-1 matches; pending ones are swept within minutes.
  - v10.90: an episode whose sent download failed (incomplete on usenet) is looked for again on the next Hunter run instead of waiting 3 days.
  - v10.89: when the same file sat in two Sonarr slots, the slot it leaves is searched right away (its own episode is still wanted).
  - v10.88: an extra copy in a second slot is removed on its own when AniDB's hash ties it and the kept copy is tied by hash or by your manual link.
  - v10.87: the Hunter counts a crossover film as owned when its own AniDB entry already has the file in Shoko ('Lupin The 3rd vs. Cat's Eye' held by Lupin III S00E52 is not grabbed again for Cat's Eye S00E03; the slot is unmonitored).
  - v10.86: the same file in two Sonarr slots is kept in the slot whose TVDB episode Shoko links (Bakuman 'Yay and Nay' = S01E25 'Yes and No', not S01E03), and the runtime check now really runs. After a remap, Shoko's records of moved files that point only at their old location are cleared and the folders rescanned when Shoko's own cleanup fails.
  - v10.85: open Arr Guard findings get the automatic fixes within the hour (the queue watcher starts the pass), not only after the 6-hour scan.
  - v10.84: a whole second release of a show at another resolution (480p Blu-ray beside the 1080p HD Remaster) is marked as variations in Shoko on its own, so Release Management stops listing it as duplicates; nothing is deleted.
  - v10.83: before a remap or a delete of extra copies, a finished download Sonarr still tracks leaves Sonarr's queue (the client keeps seeding it), so Sonarr can't import the same files again into the emptied slots. Arr Guard deletes more than 3 extra copies on its own only when AniDB's hash proves every one (up to 30, a whole pack imported twice).
  - v10.82: Arr Guard moves files on its own when every misplaced file is tied to its episode by AniDB's hash and its right slot is empty (a fan pack's own season split, like a Saint Seiya 'S02' that is episodes 16-31).
  - v10.81: 'any version' skips French-scene releases ('Goldorak.S01E70.MULTi...': French and Japanese audio, French subtitles only) and other releases made only for viewers of another language, also when Sonarr recognises them.
  - v10.80: 18+ suggestions look only at shows added since the last look (the library was already tagged). 'Any version' now takes a whole-season pack Sonarr can't tie to the show ('[Various Groups] Getter Robo S01 (1973) 1 - 51') and single episodes it doesn't recognise, when the name is exactly this show, the season tag and year agree and the range is the whole season; releases named for another anime's main title from another year ('SAINT SEIYA - Knights of the Zodiac' is the 2019 Netflix series) and releases made only for other-language viewers ('[Leg: ...]') stay out; low-quality release groups are accepted as a last resort like AV1; 24 season searches per run.
  - v10.79: a download Sonarr can't parse ('Unknown series', 'Unable to parse download') is imported using Sonarr's own grab records for which episodes of which series it was grabbed for, when the files read cleanly; leftovers whose episodes are already imported are cleared from the queue. 'Any version' takes an AV1 release when nothing else exists: wrong codec beats no copy for old shows (other penalised formats, like foreign audio, still stay out).
  - Then: a download stalled for 24 h (no seeds or connections), still downloading after 7 days, failed, or blocked at import for 72 h is removed and blocklisted, and its still-missing episodes or movie are searched again.
- **Adopting hand-added folders**
  - `matcher/adopt.py` moves a pack dropped straight into the library into Sonarr/Radarr using what Shoko proved by hash: films (an AniDB *Movie* with one TMDB id) go to Radarr, staged through Radarr's own share; every other file goes to the TVDB slot the mapping lists give its AniDB episode. Missing series/movies are added first (your profile and root folder, no search). Files are moved, never copied; anything without a certain slot, or whose slot already has a file, stays where it is. Film copies Radarr already holds at least as well can be deleted.
  - Weekly, new hand-added folders are adopted automatically when every video in them has a certain place (moved, never deleted; at most 5 a week); the rest are listed in the log for you.
- **Self-maintenance**
  - The scheduler and the job worker survive any error in a cycle; a weekly maintenance job drops poster fingerprints unused for 90 days, prunes old logs and compacts the database; the groups AI review runs daily when Auto-Sort is on; folders the app creates belong to the media user (nobody:users), so Sonarr/Radarr can always move files in and out.
- **Housekeeping (automatic)**
  - Downloads blocked at import for 2+ days that can't add anything (Sonarr says they're no upgrade, or every episode they'd fill already has a file, as when *Part 2 - 10* is read as episode 10) are removed from the queue and blocklisted; a film grabbed as a Sonarr special that Radarr already has is removed right away.
  - The same file (same hash) in Radarr's movie folder and as a Sonarr special: Sonarr's copy is removed and its special unmonitored.
  - **Auto-Guard** (off by default; turn it on in Arr Guard): every scheduled run plans the Arr Guard findings, applies safe remaps and alternate-order dismissals, and deletes a file only when Shoko's hash proves it is a copy of an episode another slot already holds (90%+, at most 3 files). Everything else waits for you.
  - Series without a TMDB link are linked from the mapping lists (a movie for one-episode entries, a show otherwise), and unlinked again when the TMDB title shares no word with the AniDB titles.
- **Next-best releases (Arr Guard: Next-Best)**
  - When no release reaches your profile's minimum custom-format score, the hunter takes the best one below it, with strict rules: only for missing items (never replacing a file), out for 14+ days, only releases refused for the minimum score alone with a score of 0 or more (never raws, obfuscated or other penalised formats, never anything refused for quality, size or language). Highest score wins, then SeaDex, then availability; it's taken from Sonarr/Radarr's own interactive search (a season search when most of a season is missing, so a season pack is judged as one) with their "download anyway", 6 searches per run at most, and they upgrade it once a better release appears. Never for a profile whose minimum can only be reached through a dub or dual-audio format (a dub-only show): there the minimum is the language you asked for, so nothing below it is taken.
- **SeaDex upgrades (Arr Guard: SeaDex Upgrades)**
  - Every hunter run compares 60 library series with [SeaDex](https://releases.moe). Whether the library already holds a SeaDex release is known exactly: Shoko knows every file's byte size, and SeaDex lists the size of every file in its releases. The library copy's audio languages say whether it has an English dub.
  - The target is a dual-audio release over one without, then SeaDex *Best* over *Alt*, on public trackers only. A library copy with an English dub (or with unknown audio languages) is never swapped for a release without one. When two releases tie, or SeaDex's notes warn about the pick (incomplete, broken, missing episodes), the LLM reads the notes and chooses, or says keep.
  - Before any search, items that aren't monitored are skipped, and so are copies your profile already scores at least as high at the same quality (TRaSH's tier lists don't include every SeaDex muxer, and grabbing past the profile would make Sonarr upgrade straight back).
  - The exact torrent is found through Prowlarr by its info hash or Nyaa page (a usenet copy with the same title and size is preferred), Sonarr/Radarr's parser must map it to this show's episodes or this movie, and it goes to the release push, so **your profile has the final say**. At most 8 searches and 300 GB per run, no single pack over 200 GB (left for you), and the download disk keeps 400 GB free. Each series is compared again after 30 days. Decisions are in the Debug Report (`release_hunter.seadex`).
- **Real-time Shoko SignalR and self-healing loop**
  - Connects to Shoko's `/signalr/aggregate` hub: `FileNotMatched` triggers an immediate match, `FileMatched` an immediate ED2K audit.
  - Queues AVDump3 automatically, rescans manual links on an age-based schedule (12 h → 2 d → 7 d → 30 d) and tracks **AniDB Upgraded** graduations.
- **Overrides and diagnostics**
  - Permanent per-show overrides: ignore the Arr audit for a show, or map a TVDB season to an AniDB ID with an episode offset.
  - Built-in **System Health** check and a **Debug Report** JSON export.

---

## How the pipeline works

```text
New file imported (Sonarr / Radarr)
        │
        ▼
[1] Stage 1 Grab Guard (pre-rename) ──► flags / auto-blocklists bad grabs before import
        │
        ▼
[2] Shoko Server native ED2K hash + offline importer
        ├── Matched ──────► SignalR FileMatched ──► Stage 2 ED2K audit (misfiles & duplicates)
        └── Unrecognized ─► SignalR FileNotMatched / webhook waiter
                              ├── Pass 1: AniBridge + *Arr + runtime/audio guards (no GPU)
                              └── Pass 2: local Ollama agent + AniList + SearXNG (yields to Jellyfin)
        │
        ▼
[3] Background self-healing (auto-AVDump + tiered manual-link rescans → AniDB Upgraded)
```

---

## Quick start

### Option A: Unraid (recommended)

1. Add a container using the image `ghcr.io/dumbkid234/shoko-ai-matcher:latest`.
2. **Port:** `8766` → `8766` (web UI and webhooks).
3. **Paths:**

   | Container path | Example Unraid host path | Purpose |
   |---|---|---|
   | `/data` | `/mnt/cache/appdata/shoko-ai-matcher/data` | SQLite DB (`queue.db`) and mapping caches |
   | `/root/.ollama` | `/mnt/cache/appdata/shoko-ai-matcher/ollama` | Ollama models (survive image updates) |
   | *your library path* | your anime library share | Optional, read-write. Needed for in-app remaps. Mount it at **the same path Sonarr/Radarr use**, and list it in `MEDIA_PATHS` |

4. **GPU passthrough (Unraid 7 / NVIDIA CDI):** add a device with the value `nvidia.com/gpu=all`. Don't set a low `--memory` cap: the bundled Ollama needs about 6–8 GB of RAM headroom to load an 8B model.
5. **Extra parameters:**

   ```text
   --restart=unless-stopped --env-file /mnt/cache/appdata/shoko-ai-matcher/env.list
   ```

   Or add the variables one by one, using [`.env.example`](.env.example) as a reference.

### Option B: Docker Compose

Copy `.env.example` to `.env`, fill in your URLs and API keys, then run:

```bash
docker compose up -d
```

Open `http://<your-server-ip>:8766` and choose **Tools ▾ → System Health** to confirm that every connected service, SignalR, the GPU and the mounts show OK.

Only Shoko is required. Sonarr, Radarr, Jellyfin and SearXNG are each switched on just by setting their URL (and API key), and skipped otherwise.

---

## Sonarr & Radarr webhook setup

In both Sonarr and Radarr, go to **Settings → Connect → + → Webhook**:

- **Name:** `Shoko AI Matcher`
- **URL:** `http://shoko-ai-matcher:8766/webhook/arr` (or `http://<server-ip>:8766/webhook/arr`)
- **Method:** `POST`
- **Triggers:**
  - **On Grab** (enables the Stage 1 pre-rename guard)
  - **On File Import** / **On Import**
  - **On File Upgrade** / **On Upgrade**

Click **Test**, then **Save**.

---

## Environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `SHOKO_URL` | Yes | — | Base URL of Shoko Server (e.g. `http://shoko-server:8111`) |
| `SHOKO_API_KEY` | Yes | — | Shoko Server API key |
| `OLLAMA_URL` | No | `http://127.0.0.1:11434` | Uses the bundled Ollama when `127.0.0.1`/`localhost`; point elsewhere to use an external Ollama |
| `OLLAMA_MODEL` | No | `qwen3:8b` | Ollama model used by the AI agent and task planner |
| `OLLAMA_NUM_CTX` | No | `8192` | Context window for every LLM call. One shared value means the model stays loaded instead of reloading for each feature (each reload costs ~15 s) |
| `OLLAMA_NUM_THREAD` | No | physical cores the container is pinned to | CPU threads for LLM calls to the bundled Ollama. Ollama sizes its thread pool from all host cores and ignores CPU pinning; on a pinned container that oversubscribes the allowed CPUs (a partly offloaded 30b ran 0.7 tokens/s instead of 32). Set `0` to leave it to Ollama |
| `POSTER_BATCH` | No | `400` | Series checked per Posters run (oldest checks first). Each run fingerprints small thumbnails only; a large library is covered over a few scheduled runs |
| `AUTO_PULL_MODEL` | No | `true` | Pull `OLLAMA_MODEL` into `/root/.ollama` on startup if it's missing |
| `SONARR_URL` | No | — | Sonarr v3/v4 URL for your anime series (legacy name `ANIME_SONARR_URL` also works) |
| `SONARR_API_KEY` | No | — | Sonarr API key (legacy `ANIME_SONARR_API_KEY`) |
| `RADARR_URL` | No | — | Radarr v3+ URL for your anime movies (legacy `ANIME_RADARR_URL`) |
| `RADARR_API_KEY` | No | — | Radarr API key (legacy `ANIME_RADARR_API_KEY`) |
| `JELLYFIN_URL` | No | — | Jellyfin URL. With `JELLYFIN_API_KEY`, enables GPU VRAM yielding during transcodes |
| `JELLYFIN_API_KEY` | No | — | Jellyfin API key (yielding stays off until both are set) |
| `VRAM_PAUSE_THRESHOLD_MB` | No | `1100` | Pause and unload Ollama when Jellyfin's estimated transcode VRAM exceeds this (MiB) |
| `SEARXNG_URL` | No | — | SearXNG URL with the JSON format enabled. Web search is off when unset |
| `LLAMA_MODEL` | No | — | GGUF model for the bundled llama.cpp server, e.g. `/models/Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf` (mount a host folder at `/models`). Empty = not started |
| `LLAMA_MODEL_URL` | No | — | Where to download `LLAMA_MODEL` from when it is missing (e.g. its Hugging Face `resolve/main/...gguf` link) |
| `LLAMA_ARGS` | No | `--n-cpu-moe 40 --ctx-size 32768 -b 2048 -ub 512 --flash-attn on --threads 16` | Extra llama-server options. `--n-cpu-moe` keeps that many layers' experts in system RAM: higher = less VRAM (40 ≈ 3.3 GB for Qwen3.6-35B-A3B, 34 with `-ub 2048` ≈ 6.3 GB and faster) |
| `LLM_OPENAI_URL` | No | — | An outside OpenAI-compatible chat server (llama.cpp `llama-server`). Leave empty to use the bundled server (`LLAMA_MODEL`); Ollama stays the fallback |
| `LLM_OPENAI_MODEL` | No | `llama.cpp` | Name shown in telemetry for that server's model |
| `TMDB_API_KEY` | No | — | TMDB v3 API key or v4 read token (free at themoviedb.org). Adds TMDB's alternative episode orders to Arr Guard's episode-order check |
| `SEARXNG_ENGINES` | No | `bing,yahoo` | SearXNG engines the matcher asks first; empty uses SearXNG's defaults. DuckDuckGo and Google often block self-hosted instances |
| `PROWLARR_URL` | No | — | Prowlarr URL (e.g. `http://prowlarr:9696`). Enables the Release Hunter |
| `PROWLARR_API_KEY` | No | — | Prowlarr API key (Settings → General) |
| `HUNT_DRY_RUN` | No | `false` | `true` makes the Release Hunter search and check but send nothing (for testing) |
| `MEDIA_PATHS` | No | — | Comma-separated container paths of your library mounts, checked in System Health (e.g. `/anime,/anime-movies`) |
| `FORCE_IPV4` | No | `false` | Resolve hostnames over IPv4 only. Set `true` if your network has broken IPv6 |
| `AUTO_AVDUMP` | No | `true` | Queue each new unrecognized file for Shoko AVDump3 once |
| `SEED_PROTECT_TRACKERS` | No | `torrentleech\|bakabt` | Indexer names (`\|`-separated) whose downloads the app never deletes from the download client, so they keep seeding |
| `PRE_RESCAN_COOLDOWN_HOURS` | No | `12` | Minimum hours between priority AniDB pre-rescans of the same file |
| `SCAN_INTERVAL_HOURS` | No | `6` | Background scan and manual-link graduation interval |
| `WEBHOOK_DELAY_SEC` | No | `90` | Fallback delay when a webhook contains no filename |
| `WEBHOOK_MAX_WAIT_SEC` | No | `900` | Maximum seconds to wait for Shoko to finish hashing large files |
| `PORT` | No | `8766` | Web UI and webhook HTTP port |

---

## Web UI tabs

- **Pending:** unrecognized Shoko files with confidence scores, *Early Release* / *Check Metadata* flags, the Pick dialog (local search and global AniDB import) and a full debug trace.
- **Arr Guard:** show cards grouped by problem: pre-rename bad grabs, stuck queue downloads (Smart Import), swapped packs (Preview Remap, Undo Remap), wrong or duplicate files (Delete, Blocklist & Search), cross-app duplicates (Delete & Unmonitor S00), and Ask AI to Plan Fixes.
- **Overrides:** permanent per-show rules (ignore the Arr audit, or a custom TVDB season → AniDB ID + offset).
- **Shoko Groups:** lays groups out like Western TV (Shokofin: group = show, series = seasons). How links are judged:
  - *Same show:* continuity (sequels, prequels), same-cast continuations (*Horimiya: The Missing Pieces*), and films, OVAs and specials, spin-off films included.
  - *One show per universe* (toggle): the AI leans towards one show for a franchise sold as one brand (Macross, Garo). A shared world with a different story and cast stays separate (White Album 2, Burn the Witch). These are always AI questions, decided with your past calls.
  - *Own show* (toggles): spin-off series with another cast (Railgun vs Index), remakes and alternate versions (Kanon 2002 vs 2006), alternate universes, parodies and crossovers.
  - *Keep Versions Together* (per collection, Collections view): remakes/alternate versions inside that collection stay one show, e.g. Fate/stay night 2006 + Unlimited Blade Works + Heaven's Feel.
  - Anything else is a matter of taste and goes to the AI, which is given these rules plus your own preferences.
  - The AI's reference material: AniDB/AniList relations (with a glossary of what each relation means), MyAnimeList's related entries (via the free Jikan API), TVDB via Sonarr, each series' main characters from AniDB (via Shoko) and how many of them lead the current and candidate shows, the opening and the plot section of the English Wikipedia article (fetched directly; no SearXNG needed), r/anime's curated watch-order wiki when Reddit allows it, and SearXNG results limited to trusted anime sites. Everything is cached for 30 days (cast data 14); a source that fails is retried the next day. The Debug Report shows each source's status under `groups.sources`.
  - Checks on every AI suggestion before you see it: it must be backed by relation or TVDB data; a split is refused when the strand shares at least 75% of its main characters with the rest of the show and nothing in the data calls it a spin-off, remake, alternate universe or other show (your same-cast rule, whatever the marketing says); a move away from the show its main characters lead is refused; and a second pass argues the strongest case against the change, which must survive it (a veto needs at least 60% confidence). When the main-cast data clearly backs the change (a split whose leads mostly differ, or a move into the show at least 75% of its main characters lead), your same-cast rule decides and the second pass can't argue it away with continuity. Locked collections are never touched.
- **Reasoning model (optional):** the Groups tab's *Reasoning model* switch answers the grouping AI with a larger model (`OLLAMA_REASON_MODEL`, default `qwen3:30b`, a mixture-of-experts model that runs partly on the CPU) with step-by-step thinking. File matching stays on `OLLAMA_MODEL`. Safeguards: it is used only when MemAvailable >= its size + `REASON_RAM_MARGIN_GB` (default 3), otherwise that case falls back to the fast model; Ollama keeps one model loaded, one request at a time, unloads after 2 minutes, and reserves 1.5 GB of VRAM for Jellyfin (`OLLAMA_GPU_OVERHEAD`). Recommended container flags: `--memory=24g --memory-swap=24g --oom-score-adj=500 --cpu-shares=256` and pin the container to idle cores.
- **Posters:** finds larger copies of the AniDB poster (TMDB/AniList), applies strong matches and pushes them to Jellyfin. Artwork is fingerprinted with the standard library only and may be JPEG, PNG or GIF (AniDB still serves some older posters as GIF).
  - *Textless first:* TMDB tags posters that carry a title logo with the logo's language; untagged ones are clean artwork. A clean copy always wins, a copy with a logo is only used when no clean one exists, and is swapped automatically once one turns up.
  - *Through title logos:* a copy with a title logo or a credits banner differs from the clean AniDB poster in that part only. A second comparison leaves out the quarter of the poster where the two disagree most; the same artwork still matches at 0.95+ there (different artwork stays under ~0.89), so such a copy counts as the same artwork instead of waiting for review.
  - *Unique per season:* only copies of each entry's own AniDB artwork are applied automatically. Different artwork is offered for review only when it is provably that entry's: a TMDB season poster (not Specials) whose episode count matches, never a show-wide image every season shares, never one another entry already uses.
- **Approved / AniDB Upgraded / Manual Links / Ignored:** the full audit trail, with 1-click Undo Link and graduation tracking.

---

## Documentation & internals

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the module layout, matching tiers, safety guardrails and REST API endpoints.
