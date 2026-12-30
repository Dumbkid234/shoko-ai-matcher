"""Shoko Web UI-inspired dark theme interface for Shoko AI Matcher (version comes from /api/state)."""

UI_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Shoko AI Matcher</title>
<style>
:root{
  --bg:#17181F; --surface:#20222E; --surface2:#262938; --input:#14161D;
  --border:#2F3447; --text:#E6E8F0; --muted:#939BB2;
  --accent:#4F8BFF; --accent-h:#6BA0FF; --accent-bg:rgba(79,139,255,.16);
  --ok:#22C55E; --ok-bg:rgba(34,197,94,.16);
  --warn:#F59E0B; --warn-bg:rgba(245,158,11,.16);
  --err:#EF4444; --err-bg:rgba(239,68,68,.16);
  --vio:#A78BFA; --vio-bg:rgba(139,92,246,.18);
}
*{box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Inter',system-ui,-apple-system,sans-serif;margin:0;padding:0;line-height:1.45}
.topbar{background:var(--surface);border-bottom:1px solid var(--border);padding:12px 22px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:17px;letter-spacing:-.2px}
.logo{width:28px;height:28px;border-radius:8px;background:linear-gradient(135deg,#4F8BFF,#7C3AED);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:14px;color:#fff}
.pills{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-left:auto}
.pill{background:var(--input);border:1px solid var(--border);padding:4px 10px;border-radius:999px;font-size:12px;color:var(--muted)}
.pill.paused{background:var(--warn-bg);border-color:var(--warn);color:#FDE68A}
button.pill{cursor:pointer;font-weight:500}
.pill.busy{background:var(--accent-bg);border-color:var(--accent);color:#BFD3FF}
.pill.fail{background:var(--err-bg);border-color:var(--err);color:#FCA5A5}
#jobs-panel{display:none}
#jobs-panel .jhead{display:flex;align-items:center;gap:10px;margin-bottom:6px}
#jobs-panel .jrow{display:flex;gap:10px;align-items:center;padding:7px 0;border-bottom:1px solid var(--border);font-size:13px}
#jobs-panel .jrow:last-child{border-bottom:none}
#jobs-panel .jmsg{color:var(--muted);flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#jobs-panel .jsec{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);margin-top:10px}
.wrap{max-width:1620px;margin:0 auto;padding:18px 22px}
.navrow{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;background:var(--surface);border:1px solid var(--border);padding:4px;border-radius:10px}
.tabs button{background:transparent;border:1px solid transparent;color:var(--muted);padding:7px 12px;border-radius:7px;cursor:pointer;font-size:13px;font-weight:500;transition:all .15s}
.tabs button:hover{color:var(--text);background:var(--surface2)}
.tabs button.on{background:var(--accent);color:#fff;font-weight:600}
.tabs button.alert-tab{color:#FDBA74;border-color:rgba(245,158,11,.45)}
.ctrl{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-left:auto}
button{background:var(--surface2);color:var(--text);border:1px solid var(--border);padding:7px 12px;border-radius:8px;cursor:pointer;font-size:13px;font-weight:500;transition:all .15s}
button:hover{border-color:var(--accent);filter:brightness(1.1)} button:disabled{opacity:.45;cursor:wait}
button.pri{background:var(--accent);border-color:var(--accent);color:#fff}
button.ok{background:#1B5E3A;border-color:#22C55E;color:#DCFCE7}
button.warn{background:#7A2426;border-color:#EF4444;color:#FEE2E2}
button.imp{background:#4C1D95;border-color:#8B5CF6;color:#EDE9FE}
button.tog-on{background:var(--ok-bg);border-color:var(--ok);color:#86EFAC}
button.tog-off{background:var(--surface);border-color:var(--border);color:var(--muted)}
button.tog-danger{background:var(--err-bg);border-color:var(--err);color:#FCA5A5}
input[type=search],input[type=text],input[type=number],select{background:var(--input);color:var(--text);border:1px solid var(--border);padding:7px 11px;border-radius:8px;font-size:13px;outline:none}
input:focus,select:focus{border-color:var(--accent)}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:12px 14px;margin-bottom:14px}
#tools-bar,#audit-bar,#ov-bar,#grp-bar,#pst-bar,#nsfw-bar{display:none;gap:8px;flex-wrap:wrap;align-items:center}
#prog-card{display:none}
#prog-top{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;font-size:13px}
#prog-stage{padding:2px 9px;border-radius:999px;font-weight:700;font-size:11px;text-transform:uppercase;letter-spacing:.4px}
#prog-meta{margin-left:auto;color:var(--muted);font-size:12px;font-family:ui-monospace,monospace}
#prog-track{width:100%;height:9px;background:var(--input);border:1px solid var(--border);border-radius:999px;overflow:hidden;position:relative}
#prog-fill{height:100%;width:0%;border-radius:999px;transition:width .35s ease}
#prog-fill.c-blue{background:linear-gradient(90deg,#3B82F6,#60A5FA)}
#prog-fill.c-purple{background:linear-gradient(90deg,#7C3AED,#C084FC)}
#prog-fill.c-green{background:linear-gradient(90deg,#16A34A,#4ADE80)}
#prog-fill.c-amber{background:linear-gradient(90deg,#D97706,#FACC15)}
#prog-fill.indet{width:35%!important;position:absolute;animation:indet 1.4s ease-in-out infinite}
@keyframes indet{0%{left:-35%}50%{left:45%}100%{left:100%}}
#prog-sub{margin-top:6px;font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#errbox{display:none;background:var(--err-bg);border:1px solid var(--err);color:#FECACA;padding:10px 14px;border-radius:8px;margin-bottom:14px;font-size:13px}
.tbl-wrap{background:var(--surface);border:1px solid var(--border);border-radius:10px;overflow:hidden}
table{width:100%;border-collapse:collapse}
th,td{padding:11px 14px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top;font-size:13px}
th{background:var(--surface2);color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.4px}
tr:last-child td{border-bottom:none}
tr.subrow td{background:var(--input)}
.mono{font-family:ui-monospace,monospace;word-break:break-word;max-width:460px}
.dim{color:var(--muted)} .acts{white-space:nowrap} .acts button{margin:0 4px 4px 0;padding:5px 10px;font-size:12px}
.b{padding:2px 8px;border-radius:999px;font-weight:600;font-size:11px;display:inline-block}
table.sub{width:100%;margin-top:6px}table.sub td{padding:4px 6px;font-size:12px;border-top:1px solid var(--border)}
.evd{margin-top:6px;font-size:12px}.evd summary{cursor:pointer;color:var(--accent,#4F8BFF)}.evd ul{margin:4px 0 6px;padding-left:18px}.evd li{color:var(--muted)}.evd li.evh{color:var(--text);font-weight:600;list-style:none;margin-left:-14px}.evd li.evw{color:var(--warn)}.evd li.evok{color:#86EFAC}
.hi{background:var(--ok-bg);color:#86EFAC} .md{background:var(--warn-bg);color:#FDE047} .lo{background:var(--err-bg);color:#FCA5A5}
.av{background:var(--accent-bg);color:#93C5FD;margin-left:4px}
.newb{background:var(--vio-bg);color:#DDD6FE;margin-left:4px}
.early{background:rgba(14,165,233,.18);color:#7DD3FC;margin-left:4px}
.mwarn{background:var(--warn-bg);color:#FDE68A;margin-left:4px}
.grad{background:var(--ok-bg);color:#86EFAC;margin-left:4px}
.aibox{margin-top:7px;padding:7px 10px;background:var(--input);border:1px solid var(--border);border-radius:8px}
.mbg{display:none;position:fixed;inset:0;background:rgba(10,11,16,.78);z-index:110;align-items:center;justify-content:center;backdrop-filter:blur(2px)}
.mcard{background:var(--surface);border:1px solid var(--border);border-radius:12px;width:min(840px,95vw);max-height:88vh;display:flex;flex-direction:column;padding:18px;gap:10px;box-shadow:0 12px 40px rgba(0,0,0,.55)}
.mscroll{overflow:auto;max-height:52vh;background:var(--input);border:1px solid var(--border);border-radius:8px;padding:8px}
.eprow{display:flex;align-items:center;gap:8px;padding:5px 6px;border-bottom:1px solid var(--surface2);font-size:13px;cursor:pointer}
.eprow:hover{background:var(--surface2)}
.srow{display:flex;justify-content:space-between;align-items:center;padding:7px 10px;cursor:pointer;border-bottom:1px solid var(--border);font-size:13px}
.srow:hover,.srow.sel{background:var(--accent-bg)}
#toast{position:fixed;bottom:20px;right:20px;background:var(--surface2);border:1px solid var(--accent);color:#fff;padding:10px 16px;border-radius:10px;font-size:13px;display:none;z-index:200;box-shadow:0 8px 24px rgba(0,0,0,.5)}
</style></head><body>

<div class="topbar">
  <div class="brand"><div class="logo">S</div><span>Shoko AI Matcher <small class="dim" style="font-weight:500" id="st-ver"></small></span></div>
  <span class="dim" style="font-size:12px" id="st-status">Loading...</span>
  <div class="pills">
    <button type="button" class="pill" id="st-jobs" onclick="toggleJobs()" title="Show the background job queue: what is running, what is waiting (with Cancel), and recent results">Jobs: --</button>
    <span class="pill" id="st-sr">SignalR: --</span>
    <span class="pill" id="st-ab">AniBridge: --</span>
    <span class="pill" id="st-vram">VRAM: --</span>
    <span class="pill" id="st-av">AVDump: --</span>
    <span class="pill" id="st-last">Last: --</span>
  </div>
</div>

<div class="wrap">
  <div id="prog-card" class="panel">
    <div id="prog-top"><span id="prog-stage">WORKING</span><b id="prog-label">Running...</b><span id="prog-meta"></span></div>
    <div id="prog-track"><div id="prog-fill" class="c-blue"></div></div>
    <div id="prog-sub"></div>
  </div>
  <div id="jobs-panel" class="panel" aria-live="polite"></div>
  <div id="errbox"></div>

  <div class="navrow">
    <div class="tabs">
      <button id="t-pending" onclick="switchTab('pending')" title="Unrecognized Shoko files with proposed matches awaiting review">Pending (0)</button>
      <button id="t-audit" onclick="switchTab('audit')" title="Sonarr/Radarr queue guard, Shoko ED2K mismatches, duplicates & lossless remapper">Arr Guard (0)</button>
      <button id="t-overrides" onclick="switchTab('overrides')" title="Custom AniDB/TVDB series mapping rules & ignored Arr Audit shows">Overrides (0)</button>
      <button id="t-approved" onclick="switchTab('approved')" title="Files manually linked by Shoko AI Matcher (with Undo option)">Approved (0)</button>
      <button id="t-anidb_upgraded" onclick="switchTab('anidb_upgraded')" title="Files that graduated to native Shoko ED2K AniDB matches">AniDB Upgraded (0)</button>
      <button id="t-manual" onclick="switchTab('manual')" title="All manually linked files currently in Shoko Server">Manual Links</button>
      <button id="t-ignored" onclick="switchTab('ignored')" title="Files you chose to ignore from matching">Ignored (0)</button>
      <button id="t-groups" onclick="switchTab('groups')" title="Sanity-check Shoko groups (your Jellyfin collections via Shokofin): new entries left on their own, strays, and which series represents each collection">Shoko Groups</button>
      <button id="t-posters" onclick="switchTab('posters')" title="Upgrade AniDB posters to the same artwork in high resolution (TMDB, AniList, Kitsu, TheTVDB), or pick different artwork unique to each season, side by side">Posters</button>
      <button id="t-nsfw" onclick="switchTab('nsfw')" title="Suggestions for your 18+ Shoko tag (Jellyfin parental controls), judged against your own line; nothing is tagged until you approve">18+ Tags</button>
    </div>
    <div class="ctrl">
      <button class="pri" onclick="doAction('/scan',null,null,this)" title="Scan newly unrecognized Shoko files (Pass 1 + Pass 2 AI) & run quick Arr Audit">Scan Now</button>
      <button id="btn-auto1" onclick="toggleSetting('auto_approve_tier1',this)" title="Toggle automatic approval of 99%+ Tier-1 deterministic matches">Auto Tier-1: --</button>
      <button id="btn-aisure" onclick="toggleSetting('ai_auto_sure',this)" title="Link AI matches without asking when the AI is at least 95% sure, the episode is free and the file is exactly as long as AniDB says. Off: every AI match waits for you">Sure AI Matches: --</button>
      <button id="btn-autobl" onclick="toggleSetting('auto_blocklist_arr',this)" title="Toggle automatic cancel & blocklist of blatant bad grabs in Sonarr/Radarr queues">Auto-Blocklist: --</button>
      <button onclick="const t=document.getElementById('tools-bar');t.style.display=t.style.display==='flex'?'none':'flex'" title="Show or hide maintenance, AVDump, System Health & Debug Report tools">Tools &#9662;</button>
      <input type="search" id="q" placeholder="Filter show or filename..." style="min-width:190px" oninput="renderTable()">
    </div>
  </div>

  <div id="tools-bar" class="panel">
    <button onclick="doAction('/scan_all',null,null,this)" title="Re-run deterministic & AI matching on all currently Pending files">Re-Analyze Pending</button>
    <button onclick="doAction('/avdump_all',null,null,this)" title="Run Shoko AVDump3 on all unrecognized files to submit hashes to AniDB">AVDump All</button>
    <button onclick="doAction('/rescan_manual_all',null,null,this)" title="Ask Shoko to re-check manually linked files against AniDB for native ED2K graduation">Upgrade Manual Links</button>
    <button class="ok" onclick="doAction('/approve_high',null,null,this)" title="Approve and link all Pending proposals with confidence >= 95%">Approve All &ge;95%</button>
    <button class="pri" onclick="openHealthModal()" title="Check live connectivity to Shoko, Sonarr, Radarr, Jellyfin, Ollama, SearXNG & media mounts">System Health</button>
    <button onclick="openDebugModal()" title="Inspect or export JSON diagnostics, audit counts, AI plans & matching traces">Debug Report</button>
    <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted);cursor:pointer"><input type="checkbox" id="onlyFlag" onchange="renderTable()"> <span id="lbl-flag">Flagged (0)</span></label>
  </div>

  <div id="audit-bar" class="panel">
    <span style="font-size:13px"><b>Arr Guard:</b> Pre-rename grabs, stuck manual imports &amp; Shoko ED2K truth grouped by show.</span>
    <button class="ok" onclick="doAction('/audit_arr',null,'full=0',this)" title="Check Arr queues, recent imports, and Shoko native Duplicate Hash & Release Management lists (~2s)">Audit Queue + Recent</button>
    <button class="pri" onclick="doAction('/audit_arr',null,'full=1',this)" title="4x parallel full-library ED2K truth audit across all Shoko, Sonarr & Radarr files">Full Library Audit</button>
    <button class="imp" onclick="doAction('/ai_plan_tasks',null,null,this)" title="Have AI + guardrails propose the safest action for every open Arr Guard show">Ask AI to Plan Fixes</button>
    <button class="ok" onclick="doAction('/ai_approve_safe',null,null,this)" title="Approve non-destructive >=90% AI plans (lossless Remaps & Alt-Order Dismissals only — never deletes)">Approve Safe AI (&ge;90%)</button>
    <button onclick="openRemapAllModal()" title="Preview lossless in-place file remaps & vacated-slot retries across all open Sonarr shows">Preview Remap All</button>
    <button onclick="doAction('/verify_fixes',null,null,this)" title="Re-check every show fixed in the last 7 days (remaps, deletes, moves) against Shoko's ED2K data and Sonarr/Radarr as they are now. Read-only; details go into the Debug Report">Verify Fixes</button>
    <button onclick="doAction('/audit_clear_resolved',null,null,this)" title="Remove resolved/dismissed history rows from Recently Resolved">Clear Resolved</button>
    <button class="pri" onclick="doAction('/hunt_now',null,null,this)" title="Search Prowlarr now for monitored episodes and movies Sonarr/Radarr haven't found (and cutoff upgrades), by AniDB title and absolute numbers. Only releases Sonarr/Radarr map to exactly that episode or movie are sent, and your quality profile still decides. Results go to Jobs and the Debug Report">Hunt Missing</button>
    <button onclick="window.open('/missing','_blank')" title="Every missing episode, special and film, sorted by why it is missing and what happens next">What's Missing</button>
    <button id="btn-hfb" onclick="toggleSetting('hunt_fallback',this)" title="When no release reaches your profile's minimum custom-format score, grab the best one below it: only for missing items out 14+ days, only releases refused for the score alone with a score of 0 or more (never raws, obfuscated or other penalised formats). Sonarr/Radarr upgrade it once a better one appears">Next-Best: --</button>
    <button onclick="doAction('/specials_now',null,null,this)" title="Monitor the real specials of every monitored show: OVAs, OADs, movies and finales (20+ minutes or named so), not recaps, previews, picture dramas or other extras, and not films Radarr already has. Sonarr then searches 20 of them per run">Monitor Specials</button>
    <button id="btn-spec" onclick="toggleSetting('specials_auto',this)" title="When on, new OVA/movie specials are monitored on every scheduled run and Sonarr searches 20 more of them each time">Auto-Specials: --</button>
    <button id="btn-sdx" onclick="toggleSetting('seadex_auto',this)" title="On every hunter run, compare 60 library series with SeaDex: when SeaDex's best release (dual audio preferred, never trading an English dub away) isn't in the library, find that exact torrent and send it to Sonarr/Radarr, whose quality profile decides if it's an upgrade. The LLM reads SeaDex's notes when picks tie or the notes warn">SeaDex Upgrades: --</button>
    <button id="btn-gauto" onclick="toggleSetting('guard_auto',this)" title="On every scheduled run: plan Arr Guard findings, apply safe remaps and alt-order dismissals, and delete a file only when Shoko's hash proves it's a copy of an episode that already has a file in another slot (90%+ confidence, at most 3 files). Everything else waits for you">Auto-Guard: --</button>
    <button id="btn-hunt" onclick="toggleSetting('hunt_auto',this)" title="When on, the Release Hunter runs every 12 hours by itself and sends what it finds to Sonarr/Radarr (20 Prowlarr searches per run, so indexer API limits are respected)">Auto-Hunt: --</button>
  </div>

  <div id="nsfw-bar" class="panel">
    <span style="font-size:13px"><b>18+ Tags:</b> suggests your Shoko <i>18+</i> tag for shows whose main draw is fan service or sexual content, by your own answers. Comedies, romances, action and dark dramas with sexual content stay untagged. Every approve or reject teaches it.</span>
    <button class="pri" onclick="doAction('/nsfw_scan',null,null,this)" title="Look at shows added since the last look: the rest of franchises you tagged, and shows near the line judged against your examples. Runs by itself when new shows appear">Check New Shows</button>
    <button class="ok" onclick="doAction('/nsfw_apply_franchise',null,null,this)" title="Tag every pending suggestion that is only the rest of a franchise you already tagged">Approve Franchise Ones</button>
    <span id="nsfw-sum" class="dim" style="font-size:12px"></span>
  </div>
  <div id="pst-bar" class="panel">
    <span style="font-size:13px"><b>Posters:</b> keeps the AniDB artwork but finds it in high resolution. Only the <i>same</i> artwork qualifies (matched by image fingerprint); strong matches can be applied automatically.</span>
    <button class="pri" onclick="doAction('/posters_scan',null,null,this)" title="Check the next batch of series (oldest checks first) for a larger copy of their AniDB poster (TMDB, AniList, Kitsu, TheTVDB); when there is none, different artwork of their own is suggested">Find Posters</button>
    <button class="pri" onclick="doAction('/posters_pick',null,null,this)" title="Replace every small poster, and every one with a title logo, by the best large one of that season or film (any official artwork, clean ones first). Only posters proven to belong to the season are applied; unsure ones wait here. Posters you picked yourself stay, and every change has an Undo. Continues by itself until the library is done">Use New Posters Everywhere</button>
    <button class="ok" onclick="doAction('/posters_apply_strong',null,null,this)" title="Apply every suggestion whose artwork matches strongly (similarity 0.90+, at least 1.5x larger)">Apply Strong Matches</button>
    <button onclick="doAction('/posters_sync',null,null,this)" title="Make sure Shoko has downloaded every upgraded poster, clear Shokofin's cache and refresh those shows in Jellyfin now">Push to Jellyfin</button>
    <button id="btn-pst-auto" onclick="toggleSetting('poster_auto',this)" title="When on, scheduled runs check posters and apply strong same-artwork matches by themselves; weaker matches wait here for you">Auto-Upgrade: --</button>
    <button id="btn-pst-jf" onclick="toggleSetting('poster_jf_refresh',this)" title="After an upgrade, ask Jellyfin to re-pull that show's images so the new poster appears right away">Refresh Jellyfin: --</button>
    <span id="pst-sum" class="dim" style="font-size:12px"></span>
  </div>

  <div id="grp-bar" class="panel">
    <span style="font-size:13px"><b>Shoko Groups:</b> Western show/season layout from AniDB + AniList relations, TVDB shows and your Shoko settings. Only hard evidence is applied automatically; taste goes to review.</span>
    <span class="seg" style="display:inline-flex;gap:4px"><button id="grp-v-sug" onclick="setGrpView('sug')" title="Suggested changes, with the evidence for and against each">Suggestions</button><button id="grp-v-col" onclick="setGrpView('col')" title="Every collection with its entries: add notes for the AI, lock a collection, pin a series, or let the AI lay out a whole show">Collections</button></span>
    <button class="pri" onclick="doAction('/groups_check',null,null,this)" title="Read all Shoko series, groups and AniDB relations and list suggestions (read-only)">Check Groups</button>
    <button onclick="doAction('/groups_ai',null,null,this)" title="Ask the AI about the cases the rules can't settle (crossovers, strays, series linked only by relations your Shoko settings exclude, entries Sonarr/TVDB treats as one show). Its picks appear as Review suggestions; they are never applied automatically">AI Review</button>
    <button class="ok" onclick="doAction('/groups_apply_safe',null,null,this)" title="Apply only the SAFE suggestions: a series alone in an automatic group whose continuity relatives all live in one collection. Each can be undone">Apply All Safe</button>
    <button id="btn-autogrp" onclick="toggleSetting('auto_sort_groups',this)" title="After every scheduled scan, check groups and apply on its own: safe moves, a new lone entry joining the show your rules put it in (same cast, its film/OVA/special, TVDB's own show), and AI verdicts at 95%+ that passed the second check. Everything applied can be undone; the rest waits for review">Auto-Sort: --</button>
    <span style="display:inline-flex;gap:4px;flex-wrap:wrap" title="Your taste rules. The AI can't overrule them">
      <button id="btn-r-universe" onclick="toggleSetting('group_rule_universe',this)" title="One show per franchise universe: tells the AI to lean towards one show when the leads carry on (Garo). Same-world series with a different cast (Macross Frontier, White Album 2, Burn the Witch) stay separate. These are always AI questions, never automatic">One show per universe: --</button>
      <button id="btn-r-spin" onclick="toggleSetting('group_rule_spinoffs',this)" title="Spin-off SERIES with a different main cast (Railgun from Index) are their own show; spin-off FILMS still go in the main show. Same-cast continuations (Horimiya: The Missing Pieces) are always the same show">Spin-off series separate: --</button>
      <button id="btn-r-remake" onclick="toggleSetting('group_rule_remakes',this)" title="Remakes and alternate versions (Kanon 2002 vs 2006, FMA vs Brotherhood) are separate shows. Exceptions: mark a collection 'Keep Versions Together' in the Collections view (e.g. Fate/stay night routes)">Remakes separate: --</button>
      <button id="btn-r-cross" onclick="toggleSetting('group_rule_crossovers',this)" title="Alternate universes (AniDB 'alternative setting'), parodies and crossovers between different series are their own show">Alt-universes &amp; parodies separate: --</button>
      <button id="btn-big-model" onclick="toggleSetting('group_big_model',this)" title="Answer the grouping AI with the large reasoning model (OLLAMA_REASON_MODEL, default qwen3:30b) with step-by-step thinking: much better judgement, about 30-90 s per case, runs partly on the CPU. Downloads it (~19 GB) the first time. It is only used when enough RAM is free (its size + 3 GB); otherwise that case uses the fast model. File matching always uses the fast model">Reasoning model: --</button>
      <button id="btn-r-learn" onclick="toggleSetting('group_learn_pin',this)" title="When you move a series by hand in Shoko, the next check learns it as your decision. When on, that series is also pinned so no suggestion ever undoes your fix">Pin my Shoko fixes: --</button>
    </span>
    <span id="grp-sum" class="dim" style="font-size:12px"></span>
    <details id="grp-prefs" style="flex-basis:100%"><summary class="dim" style="cursor:pointer;font-size:12px" title="Your grouping taste, in plain words. The AI follows it (and what you applied, dismissed or undid before) over relation data">Grouping preferences for the AI</summary>
      <textarea id="grp-pref-txt" rows="3" oninput="this.dataset.dirty=1" style="width:100%;margin-top:6px;background:#17181F;color:inherit;border:1px solid #2c2f3d;border-radius:6px;padding:6px;font:inherit;font-size:12px"></textarea>
      <button onclick="saveGroupPrefs(this)" title="Save these preferences. The next AI Review re-asks every case with them">Save Preferences</button>
    </details>
  </div>

  <div id="ov-bar" class="panel">
    <select id="ov-type" onchange="document.getElementById('ov-map-fields').style.display=this.value==='map_series'?'flex':'none'">
      <option value="ignore_audit">Ignore Arr Audit Ordering (per Show)</option>
      <option value="map_series">Map TVDB Season -&gt; AniDB Series + Offset</option>
    </select>
    <input type="text" id="ov-title" placeholder="Show title (exact Sonarr/Radarr title)" style="min-width:220px">
    <span id="ov-map-fields" style="display:none;gap:6px;align-items:center;flex-wrap:wrap">
      <input type="number" id="ov-tvdb" placeholder="TVDB ID" style="width:95px">
      <input type="number" id="ov-season" placeholder="Season #" style="width:85px">
      <input type="number" id="ov-anidb" placeholder="AniDB ID" style="width:95px">
      <input type="number" id="ov-offset" placeholder="Ep Offset (0)" value="0" style="width:105px">
    </span>
    <input type="text" id="ov-note" placeholder="Note (optional)" style="flex:1;min-width:140px">
    <button class="pri" onclick="submitOverride(this)" title="Save this permanent mapping override or Arr Audit ignore rule">Add Override</button>
    <button class="imp" title="Have local AI inspect your Undo/Pick history and ALT_ORDER shows to propose reusable override rules" onclick="suggestAiOverrides(this)">AI Suggest Overrides</button>
  </div>

  <div class="tbl-wrap">
    <table><thead id="th-row"></thead><tbody id="tb"><tr><td colspan="5" class="dim" style="text-align:center;padding:28px">Loading...</td></tr></tbody></table>
  </div>
</div>

<!-- Manual Episode Picker Modal -->
<div id="modal-bg" class="mbg" onclick="if(event.target.id==='modal-bg')closePick()">
  <div class="mcard">
    <div style="display:flex;justify-content:space-between;align-items:center"><b>Manual Episode Picker</b></div>
    <div id="pick-file" class="mono dim" style="font-size:12px"></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <input type="text" id="pick-q" placeholder="Search Shoko or Global AniDB..." style="flex:1" onkeydown="if(event.key==='Enter')searchPickSeries(false)">
      <button onclick="searchPickSeries(false)" title="Search anime series already in your Shoko Server">Search Local</button>
      <button class="imp" onclick="searchPickSeries(true)" title="Search global AniDB catalog (lets you import missing series into Shoko)">Search Global AniDB</button>
    </div>
    <div id="pick-series" class="mscroll" style="max-height:145px"></div>
    <div style="display:flex;gap:8px;align-items:center">
      <input type="search" id="pick-ep-filter" placeholder="Filter episodes..." style="flex:1" oninput="renderPickEpisodes()">
      <span class="dim" id="pick-sel-info" style="font-size:12px">0 selected</span>
    </div>
    <div id="pick-eps" class="mscroll"></div>
    <div style="display:flex;justify-content:flex-end;gap:8px"><button onclick="closePick()" title="Close episode picker without linking">Cancel</button><button class="ok" onclick="submitManualPick(this)" title="Manually link this file to the selected Shoko episode(s)">Link Selected</button></div>
  </div>
</div>

<!-- Remap Preview Modal -->
<div id="remap-bg" class="mbg" onclick="if(event.target.id==='remap-bg')closeRemapModal()">
  <div class="mcard">
    <div style="display:flex;justify-content:space-between;align-items:center"><b id="remap-title">Atomic Lossless Remap Preview</b></div>
    <div id="remap-summary" class="dim" style="font-size:13px"></div>
    <pre id="remap-pre" class="mscroll" style="margin:0;font-size:12px;white-space:pre-wrap;word-break:break-word"></pre>
    <div style="display:flex;justify-content:flex-end;gap:8px"><button onclick="closeRemapModal()" title="Close remap preview without moving any files">Cancel</button><button class="ok" id="remap-apply-btn" disabled onclick="applyRemapModal(this)" title="Atomically rename files in place, rescan/rename Sonarr, clean Shoko paths & retry search for monitored vacated slots">Apply Remap &amp; Rescan Sonarr</button></div>
  </div>
</div>

<!-- Debug Report Modal -->
<div id="dbg-bg" class="mbg" onclick="if(event.target.id==='dbg-bg')closeDebugModal()">
  <div class="mcard">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <b>Diagnostics &amp; Optimization Report</b>
      <div style="display:flex;gap:8px">
        <button class="pri" title="Have local AI analyze this Debug Report and write a prioritized plain-English triage digest" onclick="runAiTriage(this)">AI Triage</button>
        <button class="ok" onclick="copyDebugReport()" title="Copy full Debug Report JSON to clipboard">Copy JSON</button>
        <button class="imp" onclick="window.location='/api/debug/report?download=1'" title="Download Debug Report as a .json file">Download .json</button>
        <button onclick="window.open('/api/debug/report','_blank')" title="Open raw Debug Report JSON in a new browser tab">Raw Tab</button>
        <button onclick="closeDebugModal()" title="Close diagnostics modal">Close</button>
      </div>
    </div>
    <div id="dbg-kpis" class="dim" style="font-size:12px"></div>
    <pre id="dbg-pre" class="mscroll" style="margin:0;font-size:12px;white-space:pre-wrap;word-break:break-word"></pre>
  </div>
</div>

<!-- System Health Modal -->
<div id="health-bg" class="mbg" onclick="if(event.target.id==='health-bg')closeHealthModal()">
  <div class="mcard">
    <div style="display:flex;justify-content:space-between;align-items:center"><b>System Health &amp; Connectivity Self-Check</b><div style="display:flex;gap:8px"><button class="pri" onclick="openHealthModal()" title="Re-run all live service & media mount checks">Re-Test</button><button onclick="closeHealthModal()" title="Close System Health modal">Close</button></div></div>
    <div id="health-meta" class="dim" style="font-size:12px">Running live checks...</div>
    <div id="health-body" class="mscroll" style="padding:10px"></div>
  </div>
</div>

<div id="toast"></div>
<script>
let curTab='pending', lastData=null, timer=null, lastDebugText='';
let pickFid=null, pickSid=null, pickSname='', pickEpisodes=[], pickSelected=new Set();
let expandedAudit=new Set(), remapTitle='', remapIsAll=false;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function toast(m){const t=document.getElementById('toast');t.textContent=m;t.style.display='block';clearTimeout(t._t);t._t=setTimeout(()=>t.style.display='none',4500);}
function switchTab(t){curTab=t;poll();}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closePick();closeRemapModal();closeDebugModal();closeHealthModal();}});

const UI_HDR={'X-Requested-With':'shoko-ai-matcher'};
function postForm(path,body){return fetch(path,{method:'POST',headers:Object.assign({'Content-Type':'application/x-www-form-urlencoded'},UI_HDR),body:body||''});}
function confirmClick(btn,path){
  if(btn.dataset.armed==='1'){btn.dataset.armed='';btn.textContent=btn.dataset.orig;doAction(path,null,btn.dataset.p,btn);return;}
  btn.dataset.orig=btn.textContent;btn.dataset.armed='1';btn.textContent='Click again to confirm';
  setTimeout(()=>{if(btn.dataset.armed==='1'){btn.dataset.armed='';btn.textContent=btn.dataset.orig;}},4000);
}
async function doAction(path,fid,extra,btn){
  if(btn) btn.disabled=true;
  let body=fid?('file_id='+encodeURIComponent(fid)):'';
  if(extra) body+=(body?'&':'')+extra;
  try{
    const r=await postForm(path,body);
    const j=await r.json();
    toast(j.msg||'Done');
    if(/^(Queued|Already queued)/.test(j.msg||'')) jobsOpen=true;
    await poll();
  }catch(e){toast('Error: '+e);}
  finally{if(btn) btn.disabled=false;}
}
let grpView='sug', lastGrpSum=null, colData=null, colLoading=false, noteDraft={}, dzOpen={}, dzText={};
function setGrpView(v){grpView=v;if(v==='col'&&!colData)loadCollections();renderTable();}
async function loadCollections(){
  if(colLoading)return; colLoading=true;
  try{const r=await fetch('/api/groups/collections',{headers:UI_HDR});colData=await r.json();}catch(e){toast('Could not load collections: '+e);}
  finally{colLoading=false;} if(curTab==='groups')renderTable();
}
async function grpAct(path,body,btn){await doAction(path,null,body,btn);if(grpView==='col')await loadCollections();}
function saveNote(gid,name,btn){const v=(noteDraft[gid]??'');grpAct('/groups_note','id='+gid+'&name='+encodeURIComponent(name)+'&note='+encodeURIComponent(v),btn).then(()=>{delete noteDraft[gid];});}
function dzToggle(k){dzOpen[k]=!dzOpen[k];renderTable();}
function dzSend(k,reason,btn){delete dzOpen[k];delete dzText[k];grpAct('/groups_dismiss','fix_key='+encodeURIComponent(k)+'&reason='+encodeURIComponent(reason||''),btn);}
function saveGroupPrefs(btn){delete document.getElementById('grp-pref-txt').dataset.dirty;doAction('/set_setting',null,'k=group_preferences&v='+encodeURIComponent(document.getElementById('grp-pref-txt').value.trim()),btn);}
function toggleSetting(k,btn){const cur=lastData&&lastData.settings?lastData.settings[k]:false; doAction('/set_setting',null,'k='+encodeURIComponent(k)+'&v='+(cur?'false':'true'),btn);}
function auditAct(p,btn){doAction(p,null,'audit_key='+encodeURIComponent(btn.dataset.key),btn);}
function approveAiTask(btn){doAction('/ai_approve_task',null,'task_key='+encodeURIComponent(btn.dataset.tkey),btn);}
function dismissAuditShow(btn){doAction('/audit_dismiss_show',null,'series='+encodeURIComponent(btn.dataset.title)+'&arr_type='+encodeURIComponent(btn.dataset.arr),btn);}
function ignoreForeverShow(btn){doAction('/override_add',null,'rule_type=ignore_audit&title='+encodeURIComponent(btn.dataset.title)+'&note=Ignored%20from%20Arr%20Guard',btn);}
function toggleAuditGroup(gk){if(expandedAudit.has(gk))expandedAudit.delete(gk);else expandedAudit.add(gk);renderTable();}

function submitOverride(btn){
  const rt=document.getElementById('ov-type').value;
  const qs=['rule_type='+encodeURIComponent(rt),'title='+encodeURIComponent(document.getElementById('ov-title').value.trim()),'note='+encodeURIComponent(document.getElementById('ov-note').value.trim())];
  if(rt==='map_series'){
    qs.push('tvdb_id='+encodeURIComponent(document.getElementById('ov-tvdb').value),'season='+encodeURIComponent(document.getElementById('ov-season').value),'anidb_id='+encodeURIComponent(document.getElementById('ov-anidb').value),'ep_offset='+encodeURIComponent(document.getElementById('ov-offset').value||'0'));
  }
  doAction('/override_add',null,qs.join('&'),btn);
}

function closeHealthModal(){document.getElementById('health-bg').style.display='none';}
async function openHealthModal(){
  document.getElementById('health-bg').style.display='flex';
  document.getElementById('health-meta').textContent='Testing all connected services & mounts...';
  document.getElementById('health-body').innerHTML='<span class="dim">Pinging services...</span>';
  try{
    const j=await (await fetch('/api/health')).json();
    document.getElementById('health-meta').textContent=`v${j.version} • RAM: ${j.rss_mb||'?'} MB • queue.db: ${j.db_mb||0} MB • AniBridge: ${(j.anibridge_edges||0).toLocaleString()} edges (${j.anibridge_age_h!=null?j.anibridge_age_h+'h old':'not loaded'})`;
    const srvRows=(j.checks||[]).map(c=>`<div class="srow"><span><span class="b ${c.ok?'hi':'lo'}">${c.ok?'OK':'FAIL'}</span> <b style="margin-left:6px">${esc(c.name)}</b> <small class="dim" style="margin-left:6px">${esc(c.detail)}</small></span><small class="dim">${c.ms} ms</small></div>`).join('');
    const mRows=Object.entries(j.mounts||{}).map(([mp,st])=>`<div class="srow"><span><span class="b ${st.exists&&st.writable?'hi':'lo'}">${st.exists&&st.writable?'RW OK':(st.exists?'READ-ONLY':'MISSING')}</span> <b style="margin-left:6px">${esc(mp)}</b></span><small class="dim">mount</small></div>`).join('');
    document.getElementById('health-body').innerHTML=srvRows+'<div style="margin-top:8px;padding:4px 10px" class="dim"><b>Container Mounts</b></div>'+mRows;
  }catch(e){document.getElementById('health-body').innerHTML='<span class="b lo">Health check failed: '+esc(e)+'</span>';}
}
function closeDebugModal(){document.getElementById('dbg-bg').style.display='none';}
async function openDebugModal(){
  document.getElementById('dbg-bg').style.display='flex';
  document.getElementById('dbg-kpis').textContent='Building report...';
  document.getElementById('dbg-pre').textContent='Loading...';
  try{
    const r=await fetch('/api/debug/report?traces=15'); const j=await r.json();
    lastDebugText=JSON.stringify(j,null,2);
    const p=j.performance||{}, h=j.system_health||{};
    document.getElementById('dbg-kpis').textContent=`RAM: ${h.process_rss_mb||'?'} MB | DB: ${h.db_size_mb||0} MB | AniBridge: ${(j.meta||{}).anibridge_edges||0} edges | Det avg: ${p.det_avg_s||0}s | AI avg: ${p.ai_avg_s||0}s`;
    document.getElementById('dbg-pre').textContent=lastDebugText;
  }catch(e){document.getElementById('dbg-pre').textContent='Error: '+e;}
}
async function runAiTriage(btn){btn.disabled=true;const pre=document.getElementById("dbg-pre");pre.textContent="Running AI Library Triage via Ollama (respects Jellyfin VRAM)...";try{const r=await fetch("/api/debug/triage");const j=await r.json();pre.textContent=j.triage||j.msg||"No output";}catch(e){pre.textContent="Triage error: "+e;}finally{btn.disabled=false;}}
async function suggestAiOverrides(btn){btn.disabled=true;toast("Analyzing history & ALT_ORDER shows with AI...");try{const r=await postForm("/ai_suggest_overrides","");const j=await r.json();const sugs=j.suggestions||[];if(!sugs.length){toast("AI found no new overrides to suggest.");return;}let box=document.getElementById("ov-ai-box");if(!box){box=document.createElement("div");box.id="ov-ai-box";box.className="panel";box.style.display="flex";box.style.flexDirection="column";box.style.gap="6px";document.getElementById("ov-bar").after(box);}box.innerHTML="<b>AI Suggested Overrides (click Apply to save):</b>"+sugs.map((s,i)=>`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:12px"><span><b>${esc(s.title)}</b> (${esc(s.rule_type)}) — ${esc(s.note)}</span><button class="ok" title="Save this AI-suggested override rule permanently" onclick="applySugOv(${i},this)">Apply</button></div>`).join("");window._aiOvSugs=sugs;toast(j.msg||"Done");}catch(e){toast("Error: "+e);}finally{btn.disabled=false;}}
async function applySugOv(idx,btn){const s=(window._aiOvSugs||[])[idx];if(!s)return;const body=new URLSearchParams({rule_type:s.rule_type,title:s.title,tvdb_id:s.tvdb_id||"",season:s.season!=null?s.season:"",anidb_id:s.anidb_id||"",ep_offset:s.ep_offset||0,note:s.note||""});await doAction("/override_add",null,body.toString(),btn);}
async function copyDebugReport(){
  if(!lastDebugText)return;
  try{await navigator.clipboard.writeText(lastDebugText);toast('Copied debug JSON!');}
  catch(e){const ta=document.createElement('textarea');ta.value=lastDebugText;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();toast('Copied debug JSON!');}
}

function closeRemapModal(){document.getElementById('remap-bg').style.display='none';remapTitle='';remapIsAll=false;}
async function openRemapModal(title){
  remapIsAll=false; remapTitle=title;
  document.getElementById('remap-title').textContent='Remap Preview — '+title;
  document.getElementById('remap-summary').textContent='Scanning Sonarr & disk...';
  document.getElementById('remap-pre').textContent='Loading...';
  const btn=document.getElementById('remap-apply-btn'); btn.disabled=true;
  document.getElementById('remap-bg').style.display='flex';
  try{
    const r=await fetch('/api/audit/remap_preview?series='+encodeURIComponent(title)); const j=await r.json();
    if(j.error){document.getElementById('remap-summary').textContent='Error: '+j.error;document.getElementById('remap-pre').textContent='';return;}
    const plan=j.plan||[], sk=j.skipped||[], vac=j.vacated||[];
    document.getElementById('remap-summary').textContent=j.mount_ok?`Safe atomic remaps: ${plan.length} | Vacated retry: ${vac.length} | Skipped: ${sk.length} | Path: ${j.path}`:('MOUNT MISSING: '+j.mount_msg);
    const lines=plan.map(m=>`[MOVE] ${m.cur} -> ${m.dst}\n       ${m.src_name}\n   ==> ${m.dst_name}`);
    if(vac.length){lines.push('\n--- INTENT-AWARE RETRY (VACATED SLOTS) ---');vac.forEach(v=>lines.push(`[RETRY] ${v.slot} (${v.title}) — ${v.monitored?'Monitored: Sonarr will auto-search after move':'Unmonitored: will not auto-search'}`));}
    if(sk.length){lines.push('\n--- SKIPPED / PROTECTED ---');sk.forEach(s=>lines.push(`[SKIP] ${s.label}: ${s.reason}`));}
    document.getElementById('remap-pre').textContent=lines.join('\n')||'Nothing to move.';
    btn.disabled=!(j.mount_ok && plan.length>0);
  }catch(e){document.getElementById('remap-summary').textContent='Preview failed: '+e;}
}
async function openRemapAllModal(){
  remapIsAll=true; remapTitle='';
  document.getElementById('remap-title').textContent='Remap Preview — ALL Safe Shows';
  document.getElementById('remap-summary').textContent='Scanning all open Sonarr shows...';
  document.getElementById('remap-pre').textContent='Loading...';
  const btn=document.getElementById('remap-apply-btn'); btn.disabled=true;
  document.getElementById('remap-bg').style.display='flex';
  try{
    const r=await fetch('/api/audit/remap_preview?all=1'); const j=await r.json();
    document.getElementById('remap-summary').textContent=j.mount_ok?`Safe shows: ${(j.shows||[]).length} | Total safe moves: ${j.total_safe||0} | Skipped: ${j.total_skipped||0}`:('MOUNT MISSING: '+j.mount_msg);
    document.getElementById('remap-pre').textContent=(j.shows||[]).map(s=>`[SHOW] ${s.title}: ${s.safe} safe, ${s.skipped} skipped${(s.vacated&&s.vacated.length)?', retry '+s.vacated.join(','):''}\n`+(s.sample||[]).map(m=>`    ${m.cur} -> ${m.dst}`).join('\n')).join('\n\n')||'No safe remaps found.';
    btn.disabled=!(j.mount_ok && (j.total_safe||0)>0);
  }catch(e){document.getElementById('remap-summary').textContent='Preview failed: '+e;}
}
async function applyRemapModal(btn){
  if(remapIsAll){await doAction('/audit_remap',null,'all=1',btn);closeRemapModal();return;}
  if(!remapTitle)return;
  await doAction('/audit_remap',null,'series='+encodeURIComponent(remapTitle),btn);
  closeRemapModal();
}

function closePick(){document.getElementById('modal-bg').style.display='none';pickFid=null;pickSid=null;pickSname='';pickEpisodes=[];pickSelected.clear();}
function renderSeriesList(items,isGlobal){
  const box=document.getElementById('pick-series');
  if(!items||!items.length){box.innerHTML='<span class="dim" style="padding:8px;display:block">No series found.</span>';return;}
  if(isGlobal){
    box.innerHTML=items.map(g=>{
      const aid=g.anidb_id, t=g.title||g.name||('AniDB #'+aid), lsid=g.shoko_id||g.series_id;
      const right=lsid?`<button class="ok" data-name="${esc(t)}" onclick="selectPickSeries(${lsid},this.dataset.name)" title="Select this existing Shoko series and load its episodes">Select #${lsid}</button>`:`<button class="imp" onclick="importAndSelectAniDB(${aid},this)" title="Import this AniDB series into Shoko and load its episodes">Import #${aid}</button>`;
      return `<div class="srow"><span><b>${esc(t)}</b> <small class="dim">(AniDB #${aid})</small></span>${right}</div>`;
    }).join('');
    return;
  }
  box.innerHTML=items.map(s=>`<div class="srow${s.series_id===pickSid?' sel':''}" data-sid="${s.series_id}" data-name="${esc(s.name)}" onclick="selectPickSeries(${s.series_id},this.dataset.name)"><span><b>${esc(s.name)}</b> <small class="dim">(Shoko #${s.series_id})</small></span><small class="dim">Load</small></div>`).join('');
}
async function openPick(fid){
  const row=(lastData&&lastData.rows||[]).find(x=>x.file_id===fid);
  pickFid=fid; pickSid=null; pickSname=''; pickEpisodes=[]; pickSelected.clear();
  document.getElementById('pick-file').textContent='#'+fid+' — '+(row?row.rel_path:'');
  document.getElementById('pick-q').value=''; document.getElementById('pick-ep-filter').value='';
  document.getElementById('pick-sel-info').textContent='0 selected';
  document.getElementById('pick-eps').innerHTML='<span class="dim">Select a series above...</span>';
  document.getElementById('pick-series').innerHTML='<span class="dim" style="padding:8px;display:block">Loading...</span>';
  document.getElementById('modal-bg').style.display='flex';
  try{
    const tr=await (await fetch('/api/trace/'+fid)).json();
    const cands=(tr&&tr.local_candidates)||[];
    renderSeriesList(cands,false);
    const isid=(row&&row.series_id)||(cands.length?cands[0].series_id:null);
    if(isid){const h=cands.find(x=>x.series_id===isid); selectPickSeries(isid,(h&&h.name)||(row&&row.series_name)||('Series #'+isid));}
  }catch(e){document.getElementById('pick-series').innerHTML='<span class="dim">Search above.</span>';}
}
async function searchPickSeries(g){
  const q=document.getElementById('pick-q').value.trim(); if(!q)return;
  const j=await (await fetch('/api/shoko/search?q='+encodeURIComponent(q)+'&global='+(g?'1':'0'))).json();
  renderSeriesList(j.items||[],g);
}
async function importAndSelectAniDB(aid,btn){
  if(btn)btn.disabled=true;
  try{
    const j=await (await postForm('/api/shoko/import_anidb','anidb_id='+aid)).json();
    if(j.error){toast('Import failed: '+j.error);return;}
    toast(j.msg||'Imported'); pickSid=j.series_id; pickSname=j.name; pickEpisodes=j.episodes||[]; pickSelected.clear();
    renderSeriesList([{series_id:pickSid,name:pickSname,anidb_id:aid}],false); renderPickEpisodes();
  }finally{if(btn)btn.disabled=false;}
}
async function selectPickSeries(sid,name){
  pickSid=sid; pickSname=name; pickSelected.clear();
  document.querySelectorAll('#pick-series .srow').forEach(el=>el.classList.toggle('sel',Number(el.dataset.sid)===sid));
  document.getElementById('pick-eps').innerHTML='<span class="dim">Loading episodes...</span>';
  const j=await (await fetch('/api/shoko/episodes?series_id='+sid)).json();
  pickEpisodes=j.episodes||[]; renderPickEpisodes();
}
function togglePickEp(eid){if(pickSelected.has(eid))pickSelected.delete(eid);else pickSelected.add(eid);document.getElementById('pick-sel-info').textContent=pickSelected.size+' selected';}
function renderPickEpisodes(){
  const flt=document.getElementById('pick-ep-filter').value.trim().toLowerCase();
  const eps=pickEpisodes.filter(e=>!flt||(`${e.type} ${e.number} ${e.title} ${e.air_date}`).toLowerCase().includes(flt));
  document.getElementById('pick-eps').innerHTML=eps.length?eps.map(e=>`<label class="eprow"><input type="checkbox"${pickSelected.has(e.episode_id)?' checked':''} onchange="togglePickEp(${e.episode_id})"><span style="min-width:92px"><b>${esc(e.type)} ${e.number??''}</b></span><span style="flex:1">${esc(e.title)}</span><small class="dim">${esc(e.air_date)}</small><span class="b ${e.has_file?'mwarn':'hi'}">${e.has_file?'HAS_FILE':'EMPTY'}</span></label>`).join(''):'<span class="dim">No matching episodes.</span>';
}
async function submitManualPick(btn){
  if(!pickFid||!pickSid||!pickSelected.size){toast('Select a series and episode(s)');return;}
  await doAction('/manual_link',pickFid,'series_id='+pickSid+'&series_name='+encodeURIComponent(pickSname)+'&episode_ids='+Array.from(pickSelected).join(','),btn);
  closePick();
}

function renderTable(){
  if(!lastData)return;
  const q=document.getElementById('q').value.trim().toLowerCase();
  const onlyFlag=document.getElementById('onlyFlag').checked;
  document.getElementById('audit-bar').style.display=(curTab==='audit'?'flex':'none');
  document.getElementById('ov-bar').style.display=(curTab==='overrides'?'flex':'none');
  document.getElementById('grp-bar').style.display=(curTab==='groups'?'flex':'none');
  document.getElementById('pst-bar').style.display=(curTab==='posters'?'flex':'none');
  document.getElementById('nsfw-bar').style.display=(curTab==='nsfw'?'flex':'none');
  const th=document.getElementById('th-row'), tb=document.getElementById('tb');

  if(curTab==='nsfw'){
    document.getElementById('nsfw-sum').textContent=lastData.nsfw_summary||'';
    th.innerHTML='<tr><th>Series</th><th>AniDB weights</th><th>Why</th><th>Confidence</th><th>Actions</th></tr>';
    const rows=(lastData.rows||[]).filter(r=>!q||r.name.toLowerCase().includes(q));
    if(!rows.length){tb.innerHTML='<tr><td colspan="5" class="dim" style="text-align:center;padding:28px">No 18+ suggestions waiting. Click Find Suggestions to check your library.</td></tr>';return;}
    tb.innerHTML=rows.map(r=>{const g=r.signals||{}, sid=r.series_id;
      const w=k=>g[k]>=0?`${k} ${g[k]}`:'';
      const mal=r.mal?` <a href="${esc(r.mal)}" target="_blank" rel="noopener" title="Open this show on MyAnimeList">MAL</a>`:'';
      let acts=r.status==='applied'?`<span class="b hi">Tagged</span><button onclick="doAction('/nsfw_undo',null,'sid=${sid}',this)" title="Take the 18+ tag off this show again">Undo</button>`
        :r.status==='rejected'?`<span class="b md">Not 18+</span><button onclick="doAction('/nsfw_undo',null,'sid=${sid}',this)" title="Reopen this suggestion and forget the decision">Undo</button>`
        :`<button class="ok" onclick="doAction('/nsfw_apply',null,'sid=${sid}',this)" title="Add the 18+ tag in Shoko; Shokofin passes it to Jellyfin">Tag 18+</button><button onclick="doAction('/nsfw_reject',null,'sid=${sid}',this)" title="Leave it untagged and remember it as an example of your line">Not 18+</button>`;
      return `<tr><td><b>${esc(r.name)}</b>${mal}</td><td><small>${[w('ecchi'),w('nudity'),w('sex')].filter(Boolean).join(' · ')}</small></td>
        <td><small>${esc(r.why||'')}</small></td><td>${r.confidence||0}%</td><td>${acts}</td></tr>`;}).join('');
    return;
  }
  if(curTab==='posters'){
    document.getElementById('pst-sum').textContent=lastData.posters_summary||'';
    [['btn-pst-auto','poster_auto','Auto-Upgrade'],['btn-pst-jf','poster_jf_refresh','Refresh Jellyfin']].forEach(([id,k,l])=>{const b=document.getElementById(id);const on=!!(lastData.settings&&lastData.settings[k]);b.textContent=l+': '+(on?'ON':'OFF');b.className=on?'ok':'';});
    th.innerHTML='<tr><th>Series</th><th>AniDB poster</th><th>Larger copy</th><th>Match</th><th>Actions</th></tr>';
    const rows=(lastData.rows||[]).filter(r=>!q||r.name.toLowerCase().includes(q));
    if(!rows.length){tb.innerHTML='<tr><td colspan="5" class="dim" style="text-align:center;padding:28px">No poster upgrades waiting. Click Find Posters to check your library.</td></tr>';return;}
    tb.innerHTML=rows.map(r=>{const d=r.detail||{}, b=d.applied||d.best||{}, ref=d.ref||{}, sid=r.series_id;
      const img=(w,k)=>`<img loading="lazy" src="/api/posters/img?sid=${sid}&which=${w}${k?'&key='+encodeURIComponent(k):''}" style="height:150px;border-radius:6px;background:#17181F" alt="">`;
      const tier=b.alt?'<span class="b md" title="Different artwork from the AniDB poster, but this entry\'s own (its season on TMDB or TheTVDB, or its own Kitsu/AniList page), and compared with every other season\'s poster: none of them shows the same picture">alt art</span>'
        :b.sim>=0.9?'<span class="b hi" title="Same artwork">strong</span>':'<span class="b md" title="Probably the same artwork: check the two images">check</span>';
      const txt=a=>a.text==null?'<span class="b md" title="Cover from another site: it may carry a title, look before you apply">may have a title</span>':a.text?'<span class="b lo" title="TMDB tags this poster with the language of its title logo ('+esc(a.lang||'')+')">title logo</span>':'<span class="b newb" title="No language tag on TMDB: clean artwork without a title logo">no text</span>';
      const pool=d.applied?[...(d.alternatives||[]),...(d.unique_alts||[])].filter(a=>a&&!a.text&&a.key!==d.applied.key):(d.alternatives||[]);
      const seenK=new Set();
      const alts=pool.filter(a=>!seenK.has(a.key)&&seenK.add(a.key)).map(a=>`<button style="font-size:11px;padding:1px 6px" onclick="doAction('/posters_apply',null,'sid=${sid}&key='+encodeURIComponent('${esc(a.key)}'),this)" title="Use this one instead: ${esc(a.source)} ${a.w||'?'}x${a.h||'?'}${a.text?' with a title logo ('+esc(a.lang||'')+')':a.text==null?', may have a title':', no text'}${a.alt?', different artwork from '+esc(a.season||'this season'):', similarity '+a.sim}">${a.alt?'alt art ':''}${esc(a.source)} ${a.w||'?'}px${a.text===false?' (clean)':''}</button>`).join(' ');
      let acts=r.status==='applied'?`<span class="b hi">${d.auto?'Auto-upgraded':'Applied'}</span>${d.synced?' <span class="b newb" title="Sent to Jellyfin at '+esc(d.synced)+'">in Jellyfin</span>':' <span class="b md" title="Not sent to Jellyfin yet: next run, or click Push to Jellyfin">pending</span>'} <button onclick="doAction('/posters_undo',null,'sid=${sid}',this)" title="Go back to the previous poster (it won't be suggested again)">Undo</button>${alts?'<div style="margin-top:6px" class="dim" title="Clean (textless) versions you can switch to">'+alts+'</div>':''}`
        :`<button class="ok" onclick="doAction('/posters_apply',null,'sid=${sid}',this)" title="Make this Shoko's preferred poster and refresh it in Jellyfin (can be undone)">Apply</button><button onclick="doAction('/posters_dismiss',null,'sid=${sid}',this)" title="Keep the current poster; this series won't be suggested again">Dismiss</button>${alts?'<div style="margin-top:6px" class="dim" title="Other matching versions">'+alts+'</div>':''}`;
      return `<tr><td><b>${esc(r.name)}</b></td><td>${img('ref')}<br><small class="dim">${esc(ref.source||'AniDB')} ${ref.w||'?'}x${ref.h||'?'}</small></td>
        <td>${img('cand',d.applied?d.applied.key:'')}<br><small class="dim">${esc(b.source||'')} ${b.w||'?'}x${b.h||'?'}${b.gain?' · '+b.gain+'x':''}${b.season?' · '+esc(b.season):''}</small><br>${txt(b)}</td>
        <td>${tier}${b.alt?'<br><small class="dim">different artwork</small>':`<br><small title="Fingerprint similarity: 1.0 = identical brightness layout">similarity ${b.sim}</small>`}${b.alt?'':b.colour!=null?`<br><small class="dim" title="Colour layout agreement (1.0 = identical colours)">colour ${b.colour}</small>`:'<br><small class="dim" title="Greyscale posters: compared on brightness only">colour n/a</small>'}</td><td class="acts">${acts}</td></tr>`;}).join('');
    return;
  }
  if(curTab==='groups'){
    document.getElementById('grp-sum').textContent=lastData.groups_summary||'';
    if(grpView==='col'&&lastData.groups_summary!==lastGrpSum){lastGrpSum=lastData.groups_summary;loadCollections();}
    const pt=document.getElementById('grp-pref-txt'); if(pt&&document.activeElement!==pt&&lastData.settings&&lastData.settings.group_preferences!=null&&!pt.dataset.dirty) pt.value=lastData.settings.group_preferences;
    document.getElementById('grp-v-sug').className=grpView==='sug'?'pri':''; document.getElementById('grp-v-col').className=grpView==='col'?'pri':'';
    if(grpView==='col'){
      th.innerHTML='<tr><th>Collection</th><th>Entries (watch order)</th><th>Your rules</th><th>Actions</th></tr>';
      if(!colData){tb.innerHTML='<tr><td colspan="4" class="dim" style="text-align:center;padding:28px">Loading collections...</td></tr>';return;}
      const roleCls={season:'hi',special:'newb',separate_show:'md',wrong_show:'lo'}, roleLbl={season:'season',special:'special',separate_show:'separate show',wrong_show:'wrong show'};
      const cols=(colData.collections||[]).filter(g=>!q||(g.name+' '+g.members.map(m=>m.name).join(' ')+' '+(g.note||'')).toLowerCase().includes(q));
      if(!cols.length){tb.innerHTML=`<tr><td colspan="4" class="dim" style="text-align:center;padding:28px">${(colData.collections||[]).length?'No collection matches the filter.':'No snapshot yet: click Check Groups.'}</td></tr>`;return;}
      tb.innerHTML=cols.slice(0,250).map(g=>{
        const ents=g.members.map(m=>`<div style="padding:2px 0">${m.main?'<span title="Represents the show (poster/description)">&#9733;</span> ':''}${esc(m.name)} <small class="dim">${esc(m.type)} ${m.year||'?'}${m.tvdb?' · TVDB '+m.tvdb+(m.tvdb_season!=null?' S'+m.tvdb_season:''):''}</small>`
          +(m.ai_role?` <span class="b ${roleCls[m.ai_role]||''}" title="${esc((m.ai_reason||'')+(m.ai_blocked?' | not suggested: '+m.ai_blocked:''))}">AI: ${roleLbl[m.ai_role]||m.ai_role}${m.ai_blocked?' (blocked)':''}</span>`:'')
          +(m.pinned?' <span class="b hi" title="Pinned: never moved by any suggestion">pinned</span>':'')
          +` <button style="padding:1px 6px;font-size:11px" data-n="${esc(m.name)}" onclick="grpAct('/groups_pin','id=${m.id}&on=${m.pinned?0:1}&name='+encodeURIComponent(this.dataset.n),this)" title="${m.pinned?'Let suggestions move this series again':'Keep this series exactly where it is: no suggestion will move it'}">${m.pinned?'Unpin':'Pin'}</button></div>`).join('');
        const draft=noteDraft[g.id]??(g.note||'');
        const rules=`<textarea rows="2" style="width:100%;min-width:200px;background:#17181F;color:inherit;border:1px solid #2c2f3d;border-radius:6px;padding:4px;font:inherit;font-size:12px" placeholder="Note for the AI, e.g. 'themed: every alternate universe'" oninput="noteDraft[${g.id}]=this.value">${esc(draft)}</textarea>
          <button data-n="${esc(g.name)}" onclick="saveNote(${g.id},this.dataset.n,this)" title="Save this note. The AI reads it whenever this collection is involved">Save Note</button>
          <button data-n="${esc(g.name)}" onclick="grpAct('/groups_versions','id=${g.id}&on=${g.versions?0:1}&name='+encodeURIComponent(this.dataset.n),this)" title="${g.versions?'Remakes/alternate versions in this collection follow your remake rule again':'Keep remakes/alternate versions together in this collection (e.g. Fate/stay night 2006, Unlimited Blade Works and Heaven\'s Feel as one show)'}" class="${g.versions?'ok':''}">${g.versions?'Versions Together: ON':'Keep Versions Together'}</button>
          <button data-n="${esc(g.name)}" onclick="grpAct('/groups_lock','id=${g.id}&on=${g.locked?0:1}&name='+encodeURIComponent(this.dataset.n),this)" title="${g.locked?'Allow suggestions for this collection again':'Freeze this collection: nothing is suggested for it or into it, by rules or AI'}">${g.locked?'Unlock':'Lock'}</button>`;
        return `<tr><td><b>${esc(g.name)}</b><br>${g.named?'<span class="b hi" title="You named this collection">named</span> ':''}${g.locked?'<span class="b md" title="Locked: no suggestions">locked</span> ':''}${g.versions?'<span class="b newb" title="Remakes/alternate versions stay together here">versions together</span> ':''}${g.open_suggestions?'<span class="b newb">'+g.open_suggestions+' suggestion(s)</span>':''}${g.ai_summary?'<br><small class="dim" title="Last whole-show AI review '+esc(g.ai_at||'')+'">AI: '+esc(g.ai_summary)+'</small>':''}</td>
          <td>${ents}</td><td>${rules}</td><td class="acts"><button data-n="${esc(g.name)}" ${g.locked?'disabled':''} onclick="grpAct('/groups_ai_show','id=${g.id}&name='+encodeURIComponent(this.dataset.n),this)" title="Ask the AI to lay out this whole show: each entry as season, special, separate show or wrong show, plus which entry should represent it. Results show here and as Review suggestions">AI: Lay Out Show</button></td></tr>`;}).join('')
        +((cols.length>250)?`<tr><td colspan="4" class="dim" style="text-align:center">${cols.length-250} more: use the filter</td></tr>`:'');
      return;
    }
    th.innerHTML='<tr><th>Series</th><th>Suggestion</th><th>Why</th><th>Actions</th></tr>';
    const kLbl={move:'Move into collection',gather:'Gather franchise',ambiguous:'Choose collection',stray:'Doesn\'t fit here',misplaced:'In the wrong show',main:'Show poster/description',ai:'AI: move into collection',ai_split:'AI: separate show',split:'Separate show (your rule)',tvdb_move:'Same Sonarr show',join:'Same show (your rule)',merge:'Merge shows (your rule)'};
    const rows=(lastData.rows||[]).filter(r=>!q||(r.title+' '+r.reason+' '+JSON.stringify(r.detail)).toLowerCase().includes(q));
    if(!rows.length){tb.innerHTML='<tr><td colspan="4" class="dim" style="text-align:center;padding:28px">No suggestions. Click Check Groups to analyse your Shoko groups.</td></tr>';return;}
    tb.innerHTML=rows.map(r=>{const d=r.detail||{}, k=r.fix_key;
      const sugg=r.kind==='main'?`Represent <b>${esc(d.to_name||'')}</b> with <b>${esc(d.series)}</b>`:((d.to_group||d.own)?`<small class="dim">${esc(d.from_name||'')}</small> &rarr; <b>${esc(d.to_name||'')}</b>${(d.cluster||[]).length>1?'<br><small class="dim">moves together: '+esc(d.cluster.join(', '))+'</small>':''}`:'<span class="dim">Move it by hand (no related collection)</span>');
      let acts='';
      if(r.status==='applied') acts=`<span class="b hi">Applied</span> <button data-k="${esc(k)}" onclick="grpAct('/groups_undo','fix_key='+encodeURIComponent(this.dataset.k),this)" title="Put this series/collection back the way it was">Undo</button>`;
      else{ if(r.kind==='main'||d.to_group||d.own) acts+=`<button class="ok" data-k="${esc(k)}" onclick="grpAct('/groups_apply','fix_key='+encodeURIComponent(this.dataset.k),this)" title="Apply this change in Shoko (can be undone)">Apply</button>`;
        acts+=`<button data-k="${esc(k)}" onclick="dzToggle(this.dataset.k)" title="Keep it as it is. You can give a reason: the AI learns from it">Dismiss</button>`;
        if(dzOpen[k]) acts+=`<div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:4px;max-width:260px">
          <button data-k="${esc(k)}" onclick="dzSend(this.dataset.k,'the facts are wrong',this)" title="The suggestion relies on a wrong fact (e.g. a made-up sequel link)">Wrong facts</button>
          <button data-k="${esc(k)}" onclick="dzSend(this.dataset.k,'themed collection: belongs here on purpose',this)" title="It sits in a themed collection on purpose">Themed on purpose</button>
          <button data-k="${esc(k)}" onclick="dzSend(this.dataset.k,'I prefer it as it is',this)" title="Correct facts, but you like it the way it is">Prefer as is</button>
          <input type="text" placeholder="Other reason..." style="flex:1;min-width:120px" value="${esc(dzText[k]||'')}" oninput="dzText['${esc(k)}']=this.value">
          <button class="ok" data-k="${esc(k)}" onclick="dzSend(this.dataset.k,dzText[this.dataset.k]||'',this)" title="Dismiss with the reason typed here (or none)">Dismiss</button></div>`;}
      const ev=d.evidence||{}, evf=(ev.for_target||[]), evc=(ev.for_current||[]);
      const evh=(evf.length||evc.length)?`<details><summary class="dim" style="cursor:pointer;font-size:11px" title="The data behind this suggestion">Evidence</summary><small>${evf.length?'<b>Ties to the target:</b> '+esc(evf.join('; '))+'<br>':''}${evc.length?'<b>Ties to where it is now:</b> '+esc(evc.join('; ')):'<b>Ties to where it is now:</b> none'}</small></details>`:'';
      const ai=d.ai?`<br><span class="b ${d.ai.action!=='keep'?'newb':'md'}" title="AI verdict (confidence)">AI ${d.ai.confidence}%: ${d.ai.action==='move'?'move':(d.ai.action==='own'?'separate':(d.ai.action==='main'?'represent':'keep'))}</span> <small>${esc(d.ai.reason||'')}</small>${d.ai.blocked?'<br><small class="dim">AI suggestion not used: '+esc(d.ai.blocked)+'</small>':''}`:'';
      return `<tr><td><b>${esc(r.title)}</b><br><span class="b ${r.safe?'hi':'md'}">${r.safe?'Safe':'Review'}</span> <span class="b newb">${esc(kLbl[r.kind]||r.kind)}</span></td><td>${sugg}</td><td><small>${esc(r.reason)}</small>${ai}${evh}</td><td class="acts">${acts}</td></tr>`;}).join('');
    return;
  }

  if(curTab==='overrides'){
    th.innerHTML='<tr><th>Rule Type</th><th>Show / IDs</th><th>Target Mapping</th><th>Note</th><th>Actions</th></tr>';
    const rows=(lastData.rows||[]).filter(r=>!q||JSON.stringify(r).toLowerCase().includes(q));
    if(!rows.length){tb.innerHTML='<tr><td colspan="5" class="dim" style="text-align:center;padding:28px">No custom overrides configured.</td></tr>';return;}
    tb.innerHTML=rows.map(r=>`<tr>
      <td><span class="b ${r.rule_type==='ignore_audit'?'hi':'newb'}">${esc(r.rule_type)}</span></td>
      <td><b>${esc(r.title||'(by ID)')}</b><br><small class="dim">${r.tvdb_id?'TVDB #'+r.tvdb_id:''} ${r.season!=null?'S'+r.season:''}</small></td>
      <td>${r.anidb_id?`AniDB #${r.anidb_id} (offset ${r.ep_offset>=0?'+':''}${r.ep_offset})`:'<span class="dim">Skip Arr Audit</span>'}</td>
      <td><small>${esc(r.note)}</small></td>
      <td class="acts"><button class="warn" onclick="doAction('/override_delete',null,'id=${r.id}',this)" title="Delete this override rule">Delete</button></td>
    </tr>`).join('');
    return;
  }

  if(curTab==='audit'){
    th.innerHTML='<tr><th>Show / Category</th><th>Summary &amp; AI Plan</th><th>Sample Mismatch</th><th>Actions</th></tr>';
    const allRows=(lastData.rows||[]).filter(r=>!q||((r.title||'')+' '+(r.target_label||'')+' '+(r.actual_label||'')+' '+(r.reason||'')+' '+(r.arr_type||'')+' '+(r.status||'')).toLowerCase().includes(q));
    if(!allRows.length){tb.innerHTML='<tr><td colspan="4" class="dim" style="text-align:center;padding:28px">No *Arr issues detected — library is clean!</td></tr>';return;}

    const openG={}, resolved=[];
    allRows.forEach(r=>{
      if(r.status!=='open'){resolved.push(r);return;}
      const gk=r.stage+'|'+r.arr_type+'|'+r.title;
      if(!openG[gk]) openG[gk]={key:gk,stage:r.stage,arr_type:r.arr_type,title:r.title,items:[]};
      openG[gk].items.push(r);
    });
    const groups=Object.values(openG).sort((a,b)=>b.items.length-a.items.length);

    let html=groups.map(g=>{
      const cnt=g.items.length, s0=g.items[0];
      const remapCnt=g.items.filter(x=>(x.reason||'').includes('Actually belongs in Sonarr S')).length;
      const blatantCnt=g.items.filter(x=>x.severity==='blatant').length;
      const isSwapped=(g.stage==='post_hash' && g.arr_type==='sonarr' && remapCnt>=1);
      const badge=g.stage==='stuck_queue'?'<span class="b md">Stuck Queue</span>':(g.stage==='dup_cross_app'?'<span class="b md">Cross-App Duplicate</span>':(g.stage==='dup_same'?'<span class="b md">Duplicate Copy</span>':(g.stage==='pre_rename'?'<span class="b newb">Pre-Rename Grab</span>':(isSwapped?'<span class="b newb">Swapped Pack</span>':'<span class="b lo">Wrong / Duplicate</span>'))));
      const sevB=blatantCnt?`<span class="b lo" style="margin-left:4px">${blatantCnt} Blatant</span>`:`<span class="b md" style="margin-left:4px">${cnt} Warn</span>`;
      const sumText=g.stage==='stuck_queue'?`<b>${cnt} stuck download(s)</b> waiting for Manual Import`:(isSwapped?`<b>${cnt} episode(s)</b> mismatched (${remapCnt} exact slots — lossless remap)`:`<b>${cnt} file(s)</b> flagged`);
      const tk=g.arr_type+'|'+g.title, task=(lastData.ai_tasks||{})[tk], exp=expandedAudit.has(g.key);

      let aiHtml='', acts='';
      if(task){
        const aLbl={remap_show:'Remap Show',cross_series_move:'Move to Correct Show',delete_blocklist_search:'Delete, Blocklist & Search',delete_unmonitor:'Delete & Unmonitor',delete_extra_dup:'Delete Inferior Copy',sort_duplicates:'Keep Better Copy in Right Slot',propose_override:'Save Permanent Override',blocklist_queue:'Blocklist Queue',rescue_queue:'Smart Import Queue',dismiss_alt_order:'Dismiss (Alt Ordering)',switch_order:'Switch Episode Order',manual_review:'Manual Review'}[task.action]||task.action;
        const aCls=(task.action==='delete_blocklist_search'||task.action==='delete_unmonitor'||task.action==='delete_extra_dup'||task.action==='blocklist_queue'||task.action==='sort_duplicates')?'lo':(task.action==='dismiss_alt_order'||task.action==='rescue_queue'?'hi':((task.action==='remap_show'||task.action==='cross_series_move')?'newb':'md'));
        let evHtml='';
        try{const ev=(JSON.parse(task.payload_json||'{}').evidence)||[];
          if(ev.length) evHtml=`<details class="evd"><summary title="What the app checked itself: runtime, release name, Shoko link and the target slot. Deletes need at least 2 independent wrong-file signals">Evidence (${ev.length} file${ev.length===1?'':'s'})</summary>`+ev.map(lines=>`<ul>${lines.map((l,i)=>`<li class="${i===0?'evh':(/^Warning/.test(l)?'evw':(/enough to delete$/.test(l)&&!/not enough/.test(l)?'evok':''))}">${esc(l)}</li>`).join('')}</ul>`).join('')+`</details>`;
        }catch(e){}
        aiHtml=`<div class="aibox"><span class="b ${aCls}">AI Plan: ${esc(aLbl)} (${task.confidence}%)</span><br><small>${esc(task.summary)}</small>${evHtml}</div>`;
        if(task.action==='remap_show') acts+=`<button class="ok" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Atomically rename shifted files in place, sync Sonarr & retry search for monitored vacated slots">Approve Remap</button>`;
        else if(task.action==='dismiss_alt_order') acts+=`<button class="ok" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Leave files untouched and mark all open alerts for this show as intentional alt-ordering">Approve Dismiss</button>`;
        else if(task.action==='rescue_queue') acts+=`<button class="ok" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Smart-import this stuck download into Sonarr/Radarr">Approve Smart Import</button>`;
        else if(task.action==='delete_blocklist_search') acts+=`<button class="warn" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Delete confirmed wrong/duplicate file(s), blocklist the release & trigger replacement search">Approve Delete+Blocklist</button>`;
        else if(task.action==='delete_unmonitor') acts+=`<button class="warn" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Delete Sonarr S00 duplicate & unmonitor so it never re-downloads (keeps Radarr copy)">Approve Delete &amp; Unmonitor</button>`;
        else if(task.action==='sort_duplicates') acts+=`<button class="warn" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Keep the better copy of each episode in its right slot: delete the worse copy, remap the better one into place; the special's slot stays monitored">Approve Keep Better Copy</button>`;
        else if(task.action==='delete_extra_dup') acts+=`<button class="warn" title="Delete the extra duplicate copy and unmonitor its slot, so it is not downloaded again (the episode keeps its file in the other slot)" data-tkey="${esc(tk)}" onclick="approveAiTask(this)">Approve Delete Inferior</button>`;
        else if(task.action==='cross_series_move') acts+=`<button class="ok" title="Atomically move misplaced file(s) into the correct Sonarr series, rescan both shows & retry vacated slots" data-tkey="${esc(tk)}" onclick="approveAiTask(this)">Approve Move to Show</button>`;
        else if(task.action==='propose_override') acts+=`<button class="ok" title="Save this AI-recommended permanent rule into Overrides" data-tkey="${esc(tk)}" onclick="approveAiTask(this)">Approve Override</button>`;
        else if(task.action==='blocklist_queue') acts+=`<button class="warn" data-tkey="${esc(tk)}" onclick="approveAiTask(this)" title="Cancel bad queued download, blocklist release & search for another">Approve Blocklist</button>`;
      }
      if(g.stage==='stuck_queue' && !(task && task.action==='rescue_queue')) acts+=`<button class="ok" data-key="${esc(s0.audit_key)}" onclick="auditAct('/audit_rescue_queue',this)" title="Smart-import this stuck Manual Interaction Required download">Smart Import</button>`;
      else if(g.stage==='dup_cross_app' && cnt===1 && s0.arr_file_id && !(task && task.action==='delete_unmonitor')) acts+=`<button class="warn" data-key="${esc(s0.audit_key)}" title="Delete Sonarr S00 duplicate & unmonitor so it never re-downloads (keeps Radarr copy)" onclick="auditAct('/audit_delete_unmonitor',this)">Delete &amp; Unmonitor S00</button>`;
      else if(g.stage==='dup_same' && cnt===1 && s0.arr_file_id && !(task && task.action==='delete_extra_dup')) acts+=`<button class="warn" data-key="${esc(s0.audit_key)}" title="Delete extra duplicate copy only (no re-search)" onclick="auditAct('/audit_delete_file',this)">Delete Extra Copy</button>`;
      else if(isSwapped) acts+=`<button class="imp" data-title="${esc(g.title)}" onclick="openRemapModal(this.dataset.title)">Preview Remap</button>`;
      else if(!task && cnt===1 && g.stage==='pre_rename') acts+=`<button class="warn" data-key="${esc(s0.audit_key)}" onclick="auditAct('/audit_blocklist',this)" title="Cancel bad queued grab, blocklist release & search again">Blocklist &amp; Remove</button>`;
      else if(!task && cnt===1 && s0.arr_file_id) acts+=`<button class="warn" data-key="${esc(s0.audit_key)}" onclick="auditAct('/audit_delete_search',this)" title="Delete wrong file from disk/Arr, blocklist release & trigger replacement search">Delete, Blocklist &amp; Search</button>`;
      acts+=`<button data-gk="${esc(g.key)}" onclick="toggleAuditGroup(this.dataset.gk)" title="Expand or collapse individual flagged files for this show">${exp?'Hide':'Details'} (${cnt})</button>`;
      if(!(task && task.action==='dismiss_alt_order')) acts+=`<button data-title="${esc(g.title)}" data-arr="${esc(g.arr_type)}" onclick="dismissAuditShow(this)">Dismiss</button>`;
      if(g.stage==='post_hash') acts+=`<button data-title="${esc(g.title)}" title="Permanently ignore Arr Audit for this show via Overrides" onclick="ignoreForeverShow(this)">Ignore Forever</button>`;

      let rowHtml=`<tr><td><b>${esc(g.title)}</b><br>${badge}${sevB}<span class="b av">${esc(g.arr_type)}</span></td><td><small>${sumText}</small>${aiHtml}</td><td class="mono"><small><b>Arr:</b> ${esc(s0.target_label)}<br><b>Why:</b> ${esc((s0.reason||'').slice(0,320))}</small></td><td class="acts">${acts}</td></tr>`;
      if(exp){
        rowHtml+=g.items.map(r=>{
          let sa='';
          if(r.stage==='stuck_queue') sa+=`<button class="ok" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_rescue_queue',this)" title="Smart-import this stuck Manual Interaction Required download">Smart Import</button>`;
          else if(r.stage==='pre_rename') sa+=`<button class="warn" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_blocklist',this)" title="Cancel & blocklist this bad queued release">Blocklist</button>`;
          else if(r.stage==='dup_cross_app' && r.arr_file_id) sa+=`<button class="warn" title="Delete Sonarr S00 duplicate & unmonitor (keeps Radarr copy)" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_delete_unmonitor',this)">Delete &amp; Unmonitor S00</button>`;
          else if(r.stage==='dup_same' && r.arr_file_id) sa+=`<button class="warn" title="Delete this extra duplicate file without re-searching" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_delete_file',this)">Delete Extra Copy</button>`;
          else if(r.arr_file_id){
            sa+=`<button class="ok" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_delete_search',this)" title="Delete wrong file from disk/Arr, blocklist release & trigger replacement search">Delete, Blocklist &amp; Search</button>`;
            sa+=`<button class="warn" data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_delete_file',this)" title="Delete & blocklist this file without triggering a new search">Delete Only</button>`;
          }
          sa+=`<button data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_dismiss',this)" title="Dismiss this individual alert (leaves file untouched)">Dismiss</button>`;
          return `<tr class="subrow"><td style="padding-left:24px"><small class="dim">${esc(r.severity.toUpperCase())}</small></td><td><small>${esc(r.target_label)}</small></td><td class="mono"><small>${esc(r.actual_label)}<br><span class="dim">${esc(r.reason)}</span></small></td><td class="acts">${sa}</td></tr>`;
        }).join('');
      }
      return rowHtml;
    }).join('');

    const rhist=lastData.remap_history||[];
    if(rhist.length){
      html+=`<tr><td colspan="4" class="dim" style="background:var(--surface2)"><b>Recent Applied Remaps (Undoable)</b></td></tr>`;
      html+=rhist.map(h=>`<tr><td><b>${esc(h.title)}</b> <span class="b hi">REMAPPED</span></td><td><small>${h.file_count} file(s) remapped</small></td><td class="mono"><small class="dim">${esc(h.path)} • ${esc(h.created_at)}</small></td><td class="acts"><button class="warn" onclick="doAction('/audit_undo_remap',null,'history_id=${h.id}',this)" title="Atomically reverse this remap back to original filenames & rescan Sonarr">Undo Remap</button></td></tr>`).join('');
    }
    if(resolved.length){
      const altCnt=resolved.filter(r=>r.status==='alt_order').length;
      const rBtn=altCnt?` <button class="warn" style="margin-left:10px;padding:3px 9px;font-size:11px" onclick="doAction('/audit_reopen_suspect_alt',null,null,this)" title="Re-open past ALT_ORDER dismissals with red flags (Radarr movies, duplicates, remap slots, or >=365d gaps)">Re-open Suspect ALT_ORDER (${altCnt})</button>`:'';
      const vSum=lastData.verify_summary?` <span style="margin-left:10px;color:${/all OK/.test(lastData.verify_summary)?'var(--muted,#9CA3AF)':'var(--warn)'}" title="Last Verify Fixes run (${esc(lastData.verify_at||'')})">${esc(lastData.verify_summary)}</span>`:'';
      html+=`<tr><td colspan="4" class="dim" style="background:var(--surface2)"><b>Recently Resolved (${resolved.length})</b>${rBtn}${vSum}</td></tr>`;
      html+=resolved.slice(0,100).map(r=>`<tr style="opacity:.78"><td><b>${esc(r.title)}</b> <span class="b hi">${esc(r.status.toUpperCase())}</span> <span class="b av">${esc(r.arr_type)}</span></td><td><small>${esc(r.target_label)}</small></td><td class="mono"><small>${esc((r.reason||'').slice(0,220))}</small></td><td class="acts"><button data-key="${esc(r.audit_key)}" onclick="auditAct('/audit_reopen',this)" title="Move this resolved alert back to Open for review or re-planning">Re-open</button></td></tr>`).join('');
    }
    tb.innerHTML=html; return;
  }

  th.innerHTML='<tr><th>File</th><th>Proposed Shoko Match</th><th>Conf / Source</th><th>Reasoning</th><th>Actions</th></tr>';
  const rows=(lastData.rows||[]).filter(r=>{
    if(onlyFlag && curTab!=='manual' && !r.meta_flag) return false;
    return !q||((r.rel_path||'')+' '+(r.series_name||'')+' '+(r.episode_label||'')+' '+(r.reason||'')+' '+(r.meta_flag||'')).toLowerCase().includes(q);
  });
  if(!rows.length){tb.innerHTML='<tr><td colspan="5" class="dim" style="text-align:center;padding:28px">Nothing here.</td></tr>';return;}
  if(curTab==='manual'){
    tb.innerHTML=rows.map(r=>`<tr><td class="mono"><small class="dim">#${r.file_id}</small><br>${esc(r.rel_path)}</td><td colspan="3"><small class="dim">Manually linked — tiered AniDB rescan checks automatically.</small></td><td class="acts"><button class="ok" onclick="doAction('/rescan_manual_one',${r.file_id},null,this)" title="Ask Shoko to re-check AniDB to upgrade this manual link to native ED2K">Rescan AniDB</button><button class="warn" onclick="doAction('/unlink_manual',${r.file_id},null,this)" title="Remove this manual link in Shoko so the file returns to unrecognized">Unlink</button></td></tr>`).join('');
    return;
  }
  tb.innerHTML=rows.map(r=>{
    const cls=r.confidence>=90?'hi':(r.confidence>=70?'md':'lo');
    const isNew=!!(r.anidb_id && !r.series_id);
    const match=(r.series_id||isNew)?`<b>${esc(r.series_name)}</b>${isNew?`<span class="b newb">New #${r.anidb_id}</span>`:''}<br><small>${esc(r.episode_label)}</small>`:`<span class="dim">No confident match</span>`;
    const av=r.avdumped_at?'<span class="b av">AVDumped</span>':'';
    const grad=curTab==='anidb_upgraded'?'<span class="b grad">Native AniDB</span>':'';
    const mf=r.meta_flag==='early_release'?'<span class="b early">Early Release</span>':(r.meta_flag==='wrong_metadata'?'<span class="b mwarn">Check Metadata</span>':(r.meta_flag==='anidb_corrected'?'<span class="b mwarn" title="AniDB later identified this file as a different episode than this app linked; the reason shows both. Its Sonarr/Radarr slot was re-checked">AniDB Corrected</span>':(r.meta_flag==='anidb_agrees'?'<span class="b grad" title="AniDB later identified this file as the same episode this app linked">AniDB Confirmed</span>':(r.meta_flag==='user_undone'?'<span class="b mwarn" title="You undid this exact link before, so it is kept out of auto and bulk approval">Undone Before</span>':''))));
    let btns='';
    if(curTab==='pending'){
      if(r.episode_id && String(r.reason||'').startsWith('[DUPLICATE')) btns+=`<button class="ok" onclick="doAction('/resolve_dup',${r.file_id},null,this)" title="Keep the better of the two copies (audio, then quality, then size): link it if it is this file, delete the other copy in Sonarr and unmonitor its slot">Resolve Duplicate</button>`;
      else if(r.episode_id) btns+=`<button class="ok" onclick="doAction('/approve',${r.file_id},null,this)" title="Approve this proposal and link the file in Shoko">Approve</button>`;
      else if(isNew){btns+=`<button class="ok" onclick="doAction('/approve',${r.file_id},null,this)" title="Import this AniDB series into Shoko and immediately link this file">Import &amp; Link</button><button class="imp" onclick="doAction('/import_anidb',${r.file_id},'anidb_id=${r.anidb_id}',this)" title="Import this AniDB series into Shoko without linking this file yet">Import Series</button>`;}
      btns+=`<button onclick="openPick(${r.file_id})" title="Manually search and pick the Shoko series & episode for this file">Pick</button><button onclick="doAction('/avdump_one',${r.file_id},null,this)" title="Run Shoko AVDump3 on this file to submit its hash to AniDB">AVDump</button><button onclick="doAction('/rescan',${r.file_id},null,this)" title="Re-run Pass 1 & AI matching on this single file">Rescan</button><button onclick="window.open('/api/trace/${r.file_id}','_blank')" title="Open the full matching decision trace JSON for this file">Trace</button><button class="warn" onclick="doAction('/ignore',${r.file_id},null,this)" title="Move this file to Ignored so future scans skip it">Ignore</button>`;
    } else if(curTab==='approved') btns+=`<button class="warn" onclick="doAction('/undo',${r.file_id},null,this)" title="Unlink this file in Shoko and return it to Pending">Undo Link</button>`;
    else if(curTab==='anidb_upgraded') btns+=`<span class="dim">Matched via ED2K</span>`;
    else btns+=`<button onclick="openPick(${r.file_id})" title="Manually search and pick the Shoko series & episode for this file">Pick</button><button onclick="doAction('/requeue',${r.file_id},null,this)" title="Restore this ignored file to Pending for matching">Re-queue</button>`;
    return `<tr><td class="mono"><small class="dim">#${r.file_id}</small>${av}${grad}${mf}<br>${esc(r.rel_path)}</td><td>${match}</td><td><span class="b ${cls}">${r.confidence}%</span><br><small class="dim">${esc(r.source)}</small></td><td><small>${esc(r.reason)}</small></td><td class="acts">${btns}</td></tr>`;
  }).join('');
}

let pollSeq=0, lastSig='', lastSigTab='', jobsOpen=false;
const fmtS=s=>{s=Math.max(0,Math.round(s||0));const m=Math.floor(s/60),r=s%60;return m?`${m}m ${String(r).padStart(2,'0')}s`:`${r}s`;};
function toggleJobs(){jobsOpen=!jobsOpen;renderJobs(lastData&&lastData.jobs);}
function cancelJob(btn){doAction('/job_cancel',null,'key='+encodeURIComponent(btn.dataset.key),btn);}
function renderJobs(jb){
  jb=jb||{}; const run=jb.running, pend=jb.pending||[], rec=jb.recent||[];
  const pill=document.getElementById('st-jobs');
  pill.textContent=run?('Jobs: 1 running'+(pend.length?`, ${pend.length} queued`:'')):(pend.length?`Jobs: ${pend.length} queued`:'Jobs: idle');
  pill.classList.toggle('busy',!!(run||pend.length));
  pill.classList.toggle('fail',!run&&!pend.length&&rec.length>0&&!rec[0].ok);
  const p=document.getElementById('jobs-panel');
  if(!jobsOpen){p.style.display='none';return;}
  p.style.display='block';
  let h='<div class="jhead"><b>Background jobs</b><span class="dim" style="font-size:12px">Run one at a time, in order. A click while busy is queued, not lost.</span><button type="button" style="margin-left:auto" onclick="toggleJobs()" title="Hide the job queue panel (the Jobs pill in the top bar reopens it)">Hide</button></div>';
  h+='<div class="jsec">Running</div>';
  h+=run?`<div class="jrow"><span class="b hi">RUNNING</span><b>${esc(run.label)}</b><span class="jmsg">${run.waiting_lock?'Waiting for another task to release its lock…':''}</span><small class="dim">${fmtS(run.elapsed_s)}</small></div>`:'<div class="jrow"><span class="jmsg">Nothing running.</span></div>';
  h+=`<div class="jsec">Waiting (${pend.length})</div>`;
  h+=pend.length?pend.map((x,i)=>`<div class="jrow"><span class="b md">#${i+1}</span><span style="flex:1">${esc(x.label)}</span><small class="dim">queued ${fmtS(x.waiting_s)} ago</small><button type="button" class="warn" data-key="${esc(x.key)}" onclick="cancelJob(this)" title="Remove this job from the queue before it starts">Cancel</button></div>`).join(''):'<div class="jrow"><span class="jmsg">Queue is empty.</span></div>';
  h+='<div class="jsec">Recent results</div>';
  h+=rec.length?rec.map(x=>`<div class="jrow"><span class="b ${x.ok?'hi':'lo'}">${x.ok?'OK':'FAILED'}</span><b>${esc(x.label)}</b><span class="jmsg" title="${esc(x.msg)}">${esc(x.msg)}</span><small class="dim">${fmtS(x.duration_s)} · ${fmtS(x.ago_s)} ago</small></div>`).join(''):'<div class="jrow"><span class="jmsg">No jobs have finished since the container started.</span></div>';
  p.innerHTML=h;
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll();});

async function poll(){
  clearTimeout(timer);
  const seq=++pollSeq, tab=curTab;
  let active=false, failed=false;
  try{
    const sig=(lastSigTab===tab)?lastSig:'';
    const j=await (await fetch('/api/state?tab='+encodeURIComponent(tab)+'&sig='+encodeURIComponent(sig))).json();
    if(seq!==pollSeq||tab!==curTab) return;
    const changed=!j.rows_unchanged||!lastData;
    if(!changed){j.rows=lastData.rows;j.ai_tasks=lastData.ai_tasks;j.remap_history=lastData.remap_history;}
    lastData=j; lastSig=j.sig||''; lastSigTab=tab;
    if(j.version){document.getElementById('st-ver').textContent='v'+j.version;document.title='Shoko AI Matcher v'+j.version;}
    const st=lastData.state||{};
    document.getElementById('st-status').textContent=st.progress||'Idle';
    const sr=document.getElementById('st-sr'); sr.textContent='SignalR: '+(st.signalr_connected?'Live':'Offline'); sr.style.color=st.signalr_connected?'#86EFAC':'var(--muted)'; sr.style.borderColor=st.signalr_connected?'#22C55E':'var(--border)';
    document.getElementById('st-ab').textContent='AniBridge: '+(lastData.anibridge_edges||0).toLocaleString()+' edges';
    document.getElementById('st-last').textContent='Last: '+(st.last_run||'Never');
    document.getElementById('st-av').textContent='AVDump: '+lastData.avdump;
    const vp=document.getElementById('st-vram');
    if(st.jf_auth_error){vp.textContent='VRAM: Jellyfin key rejected';vp.className='pill fail';vp.title='Jellyfin answered 401/403, so GPU yielding during transcodes is OFF. Check JELLYFIN_API_KEY (Jellyfin Dashboard > API Keys). Retries every 10 minutes.';}
    else{const g=lastData.gpu||null, lim=lastData.vram_limit_mb, tc=st.jf_transcodes, tcs=`${tc} transcode${tc===1?'':'s'}`;
      if(g){vp.textContent=`GPU: ${g.used_mb}/${g.total_mb} MiB · Jellyfin ${tcs}`;
        vp.title=`Measured with nvidia-smi on ${g.name}: Ollama ${g.ollama_mb} MiB, everything else ${g.other_mb} MiB (GPU load ${g.util_pct}%). The AI pauses when Jellyfin video transcodes are estimated at ${lim} MiB or more (now ~${st.jf_vram_mb} MiB).`;}
      else{vp.textContent=`Jellyfin: ${tcs} (est. ${st.jf_vram_mb}/${lim} MiB)`;
        vp.title=`Estimated GPU memory for Jellyfin video transcodes (450 MiB up to 1080p, 1100 MiB for 4K). The AI pauses at ${lim} MiB. Real GPU memory isn't shown because nvidia-smi isn't available in the container.`;}
      vp.className='pill'+(st.paused_vram?' paused':'');}
    const eb=document.getElementById('errbox');
    if(st.last_error){eb.textContent=st.last_error;eb.style.display='block';}else{eb.style.display='none';}
    const a1=!!(lastData.settings&&lastData.settings.auto_approve_tier1), bl=!!(lastData.settings&&lastData.settings.auto_blocklist_arr);
    const b1=document.getElementById('btn-auto1'), b2=document.getElementById('btn-autobl');
    b1.textContent='Auto Tier-1: '+(a1?'ON':'OFF'); b1.className=a1?'tog-on':'tog-off';
    b2.textContent='Auto-Blocklist: '+(bl?'ON':'OFF'); b2.className=bl?'tog-danger':'tog-off';
    const hb=document.getElementById('btn-hunt'), hu=!!(lastData.settings&&lastData.settings.hunt_auto);
    if(hb){hb.textContent='Auto-Hunt: '+(hu?'ON':'OFF'); hb.className=hu?'tog-on':'tog-off';}
    [['btn-hfb','hunt_fallback','Next-Best'],['btn-spec','specials_auto','Auto-Specials'],['btn-aisure','ai_auto_sure','Sure AI Matches'],['btn-sdx','seadex_auto','SeaDex Upgrades'],['btn-gauto','guard_auto','Auto-Guard']].forEach(([id,k,l])=>{const b=document.getElementById(id);if(!b)return;const on=!!(lastData.settings&&lastData.settings[k]);b.textContent=l+': '+(on?'ON':'OFF');b.className=on?'tog-on':'tog-off';});
    [['btn-r-universe','group_rule_universe','One show per universe'],['btn-r-spin','group_rule_spinoffs','Spin-off series separate'],['btn-r-remake','group_rule_remakes','Remakes separate'],['btn-r-cross','group_rule_crossovers','Alt-universes & parodies separate'],['btn-r-learn','group_learn_pin','Pin my Shoko fixes'],['btn-big-model','group_big_model','Reasoning model']].forEach(([id,k,l])=>{const b=document.getElementById(id);if(b){const on=!!(lastData.settings&&lastData.settings[k]);b.textContent=l+': '+(on?'ON':'OFF');b.className=on?'ok':'';}});
    const ag=!!(lastData.settings&&lastData.settings.auto_sort_groups), b3=document.getElementById('btn-autogrp');
    b3.textContent='Auto-Sort: '+(ag?'ON':'OFF'); b3.className=ag?'tog-on':'tog-off';
    const c=lastData.counts||{};
    document.getElementById('t-pending').textContent=`Pending (${c.pending||0})`;
    document.getElementById('t-audit').textContent=`Arr Guard (${c.audit||0})`;
    document.getElementById('t-overrides').textContent=`Overrides (${c.overrides||0})`;
    document.getElementById('t-approved').textContent=`Approved (${c.approved||0})`;
    document.getElementById('t-anidb_upgraded').textContent=`AniDB Upgraded (${c.anidb_upgraded||0})`;
    document.getElementById('t-ignored').textContent=`Ignored (${c.ignored||0})`;
    document.getElementById('lbl-flag').textContent=`Flagged (${c.flagged||0})`;
    ['pending','audit','overrides','approved','anidb_upgraded','manual','ignored','groups','posters','nsfw'].forEach(t=>{
      document.getElementById('t-'+t).className=(t===curTab?'on':(t==='audit'&&(c.audit||0)>0?'alert-tab':''));
    });

    const jb=lastData.jobs||{};
    const stActive=!!(st.running||st.paused_vram||st.stage);
    active=stActive||!!(jb.running||(jb.pending||[]).length);
    renderJobs(jb);
    const pc=document.getElementById('prog-card');
    if(stActive){
      pc.style.display='block';
      const smMap={scan_det:['Pass 1 • Deterministic','c-blue','#1E3A5F','#93C5FD'],scan_ai:['Pass 2 • AI Agent','c-purple','#4C1D95','#DDD6FE'],audit_full:['Full Library Audit','c-blue','#1E3A5F','#93C5FD'],audit_recent:['Arr Guard Audit','c-blue','#1E3A5F','#93C5FD'],remap:['Atomic Remap','c-green','#14532D','#86EFAC'],ai_plan:['AI Task Planner','c-purple','#4C1D95','#DDD6FE'],webhook:['Waiting on Shoko','c-amber','#713F12','#FDE047']};
      const sm=st.paused_vram?['VRAM Paused','c-amber','#713F12','#FDE047']:(smMap[st.stage]||['Working','c-blue','#1E3A5F','#93C5FD']);
      const ps=document.getElementById('prog-stage'); ps.textContent=sm[0]; ps.style.background=sm[2]; ps.style.color=sm[3];
      document.getElementById('prog-label').textContent=st.progress||'Working...';
      document.getElementById('prog-sub').textContent=st.sub||'';
      const pf=document.getElementById('prog-fill'), cur=Number(st.cur||0), tot=Number(st.total||0);
      const fmtT=s=>{s=Math.max(0,Math.round(s));const m=Math.floor(s/60),r=s%60;return m?`${m}m ${String(r).padStart(2,'0')}s`:`${r}s`;};
      const el=st.op_started?Math.max(0,(Date.now()/1000)-st.op_started):0;
      const meta=[];
      if(tot>0&&cur>=0){const pct=Math.min(100,Math.round((cur/tot)*100));pf.className=sm[1];pf.style.width=pct+'%';meta.push(`${cur.toLocaleString()} / ${tot.toLocaleString()} (${pct}%)`);if(el>=2)meta.push(fmtT(el)+' elapsed');if(cur>0&&cur<tot&&el>=3)meta.push('~'+fmtT((el/cur)*(tot-cur))+' left');}
      else{pf.className=sm[1]+' indet';pf.style.width='35%';if(el>=2)meta.push(fmtT(el)+' elapsed');}
      document.getElementById('prog-meta').textContent=meta.join(' • ');
    } else pc.style.display='none';

    if(changed) renderTable();
  }catch(e){failed=true;}
  finally{
    if(seq===pollSeq){clearTimeout(timer);timer=setTimeout(poll,document.hidden?30000:(failed?5000:(active?1500:10000)));}
  }
}
poll();
</script></body></html>"""
