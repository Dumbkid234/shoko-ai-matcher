"""v8.0 Active LLM Investigator, MediaInfo+SeaDex Quality Judge, Pre-Grab Semantic Guard & Library Triage."""
import json
import os
import re
import threading

from . import animedb, clients, config, db, http_pool, mappings, parser

_QUEUE_LLM_CACHE = {}
_QUEUE_LLM_LOCK = threading.Lock()


def inspect_shoko_file_quality(shoko_file_id, cache=None):
    """Fetch Shoko MediaInfo + XRefs + SeaDex status and compute a transparent quality score."""
    fid = int(shoko_file_id)
    def _run():
        f = http_pool.shoko_req("GET", f"/api/v3/File/{fid}?include=MediaInfo&include=XRefs&include=AbsolutePaths", timeout=15) or {}
        locs = f.get("Locations") or []
        rp = (locs[0].get("RelativePath") or locs[0].get("AbsolutePath") or "") if locs else ""
        fn = os.path.basename(rp.replace("\\", "/"))
        mi = f.get("MediaInfo") or {}
        vids = mi.get("Video") or []
        auds = mi.get("Audio") or []
        subs = mi.get("Text") or []
        def _fmt_name(obj):
            if isinstance(obj, dict):
                return str(obj.get("Name") or obj.get("Profile") or "")
            return str(obj or "")
        v0 = vids[0] if vids else {}
        w, h = int(v0.get("Width") or 0), int(v0.get("Height") or 0)
        res = str(v0.get("Resolution") or "") or ("2160p" if (w >= 3600 or h >= 2000) else ("1080p" if (w >= 1800 or h >= 1000) else ("720p" if (w >= 1200 or h >= 680) else (f"{h}p" if h else "?"))))
        if w >= 1800 and res not in ("2160p", "1080p"):
            res = "2160p" if w >= 3600 else "1080p"
        vcodec = (_fmt_name(v0.get("Format")) or _fmt_name(v0.get("Codec")) or str(v0.get("CodecID") or "")).upper()[:12]
        bit_depth = int(v0.get("BitDepth") or 8)
        alangs = sorted({str(a.get("LanguageCode") or a.get("Language") or "").lower()[:3] for a in auds if a.get("LanguageCode") or a.get("Language")})
        acodecs = sorted({(_fmt_name(a.get("Format")) or _fmt_name(a.get("Codec")) or str(a.get("Title") or "").split()[0]).upper()[:10] for a in auds if a.get("Format") or a.get("Codec") or a.get("Title")})
        lossless_a = any(str(a.get("CompressionMode") or "").lower() == "lossless" for a in auds)
        slangs = sorted({str(s.get("LanguageCode") or s.get("Language") or "").lower()[:3] for s in subs if s.get("LanguageCode") or s.get("Language")})
        has_orig = any(x.startswith(("ja", "jp", "zh", "chi", "ko")) for x in alangs)
        has_en = any(x.startswith("en") for x in alangs)
        dual = has_en and has_orig
        foreign_only = bool(alangs) and not has_orig and not has_en
        pfn = parser.parse_anime_filename(fn)
        grp = pfn.get("group") or pfn.get("release_group") or ""
        fn_l = fn.lower()
        src = "Remux" if "remux" in fn_l else ("BluRay" if any(k in fn_l for k in ("bluray", "bdrip", "bdmv")) else ("WEBDL" if "web" in fn_l else ("DVD" if "dvd" in fn_l else "TV")))
        is_v2 = bool(re.search(r"\b(v[2-9]|proper|repack)\b", fn_l))
        size_mb = round(int(f.get("Size") or 0) / (1024 * 1024), 1)

        s0 = (f.get("SeriesIDs") or [{}])[0]
        sm = s0.get("SeriesID") or {}
        aid = sm.get("AniDB")
        seadex_rank = None
        if aid:
            al_id = mappings.MAPPINGS.anidb_to_anilist(int(aid))
            if al_id:
                sdx = clients.seadex_lookup(al_id, cache=cache) or []
                gl = grp.lower()
                for g in sdx:
                    gn = str(g.get("group") or g).lower()
                    if gl and gn and (gl == gn or gl in gn or gn in gl):
                        seadex_rank = "Best" if (isinstance(g, dict) and g.get("isBest")) else "Alt"
                        break
                    elif isinstance(g, str) and gl and (gl == gn or gl in gn):
                        seadex_rank = "Best"
                        break

        sc = 0
        if seadex_rank == "Best": sc += 45
        elif seadex_rank == "Alt": sc += 25
        if dual: sc += 60          # Dual Audio outranks any sub-only source tier (WEB dual > BD sub-only)
        if foreign_only: sc -= 60  # e.g. FR/DE dub without the original track
        sc += {"Remux": 20, "BluRay": 14, "WEBDL": 8, "DVD": 2, "TV": 0}.get(src, 0)
        sc += {"2160p": 12, "1080p": 10, "720p": 4}.get(res, 0)
        if lossless_a or any(any(k in c for k in ("FLAC", "TRUEHD", "DTS", "MLP", "OPUS")) for c in acodecs): sc += 10
        if bit_depth >= 10: sc += 4
        if is_v2: sc += 5
        return {
            "shoko_file_id": fid, "filename": fn, "size_mb": size_mb, "source": src,
            "resolution": res, "vcodec": vcodec, "bit_depth": bit_depth, "dual_audio": dual,
            "audio_langs": alangs, "audio_codecs": acodecs, "sub_count": len(subs), "sub_langs": slangs,
            "release_group": grp, "is_v2": is_v2, "seadex": seadex_rank, "quality_score": sc,
            "anidb_id": aid, "shoko_series_id": sm.get("ID"),
        }
    return cache.get_or_set(("file_qual", fid), _run) if cache else _run()


def compare_duplicate_quality(s_fid, r_fid, cache=None):
    """Compare two Shoko file IDs (e.g. Sonarr S00 vs Radarr) and return (sonarr_info, radarr_info, verdict_str, sonarr_is_better)."""
    try:
        sq = inspect_shoko_file_quality(s_fid, cache=cache)
        rq = inspect_shoko_file_quality(r_fid, cache=cache)
        def _fmt(q):
            sd = f" SeaDex:{q['seadex']}" if q["seadex"] else ""
            da = " Dual" if q["dual_audio"] else ""
            return f"{q['release_group'] or '?'} ({q['source']} {q['resolution']} {q['vcodec']} {'/'.join(q['audio_codecs'][:2])}{da}{sd}, score={q['quality_score']})"
        diff = sq["quality_score"] - rq["quality_score"]
        verdict = f"Radarr {_fmt(rq)} vs Sonarr {_fmt(sq)}"
        return sq, rq, verdict, (diff >= 15)
    except Exception:
        return None, None, "", False


_INV_TOOLS = [
    {"type": "function", "function": {"name": "inspect_arr_details", "description": "Fetch Sonarr episodes (S00 specials + seasons) or Radarr movie metadata for this show/movie.", "parameters": {"type": "object", "properties": {"season": {"type": ["integer", "null"], "description": "Optional season filter (0 for Specials)."}}}}},
    {"type": "function", "function": {"name": "inspect_shoko_files", "description": "Fetch MediaInfo, codec, audio/sub languages, release group, SeaDex rank, quality_score & Shoko episode links for Shoko file IDs.", "parameters": {"type": "object", "properties": {"file_ids": {"type": "array", "items": {"type": "integer"}}}, "required": ["file_ids"]}}},
    {"type": "function", "function": {"name": "inspect_arr_history", "description": "Fetch original grabbed torrent/scene release name from Sonarr/Radarr history for an arr_file_id.", "parameters": {"type": "object", "properties": {"arr_file_id": {"type": "integer"}}, "required": ["arr_file_id"]}}},
    {"type": "function", "function": {"name": "search_anilist", "description": "Search AniList to verify anime/movie/OVA titles, years, formats, episode counts & AniDB IDs.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "lookup_anime_db", "description": "Offline anime database by exact title: AniDB/MAL ids, type (TV/MOVIE/OVA/SPECIAL), episode count, episode length, year. Use before search_web.", "parameters": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}}},
    {"type": "function", "function": {"name": "search_web", "description": "Search SearXNG for TMDB/TVDB/AniDB IDs, broadcast vs DVD orderings, or special editions.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "submit_plan",
        "description": "Submit your final researched action plan for human approval.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["remap_show", "delete_blocklist_search", "delete_unmonitor", "delete_extra_dup", "blocklist_queue", "rescue_queue", "dismiss_alt_order", "propose_override", "manual_review"]},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
                "summary": {"type": "string", "description": "1-2 concise evidence-backed sentences naming the exact movies/episodes/quality facts found."},
                "delete_arr_file_id": {"type": ["integer", "null"], "description": "For delete_extra_dup: specific inferior arr_file_id to delete."},
                "override_rule": {"type": ["object", "null"], "description": "For propose_override: {rule_type:'ignore_audit'|'map_series', title, tvdb_id, season, anidb_id, ep_offset, note}."}
            },
            "required": ["action", "confidence", "summary"]
        }
    }}
]


def _tool_inspect_arr(atype, title, season=None):
    try:
        if atype == "radarr":
            movies = clients.radarr_movie_list()
            m = next((x for x in movies if (x.get("title") or "").lower() == title.lower()), None)
            if not m:
                return {"error": f"Movie '{title}' not found in Radarr"}
            return {"id": m.get("id"), "title": m.get("title"), "originalTitle": m.get("originalTitle"), "year": m.get("year"), "tmdbId": m.get("tmdbId"), "imdbId": m.get("imdbId"), "hasFile": m.get("hasFile"), "file_path": (m.get("movieFile") or {}).get("relativePath"), "overview": (m.get("overview") or "")[:240]}
        sers = clients.sonarr_series_list()
        s = next((x for x in sers if (x.get("title") or "").lower() == title.lower()), None)
        if not s:
            return {"error": f"Series '{title}' not found in Sonarr"}
        eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=20) or []
        out = []
        for e in eps:
            sn = int(e.get("seasonNumber") or 0)
            if season is not None and sn != int(season):
                continue
            out.append({"slot": f"S{sn:02d}E{int(e.get('episodeNumber') or 0):02d}", "title": (e.get("title") or "TBA")[:65], "airDate": e.get("airDate") or "", "hasFile": bool(e.get("hasFile")), "arr_file_id": e.get("episodeFileId")})
        return {"series_id": s["id"], "tvdbId": s.get("tvdbId"), "year": s.get("year"), "episodes": out[:45]}
    except Exception as ex:
        return {"error": str(ex)[:180]}


def _tool_inspect_history(atype, arr_file_id):
    try:
        ep = f"/api/v3/episodefile/{int(arr_file_id)}" if atype == "sonarr" else f"/api/v3/moviefile/{int(arr_file_id)}"
        fobj = http_pool.arr_req(atype, "GET", ep, timeout=12) or {}
        out = {"relativePath": fobj.get("relativePath"), "sceneName": fobj.get("sceneName"), "originalFilePath": fobj.get("originalFilePath"), "releaseGroup": fobj.get("releaseGroup")}
        sid = fobj.get("seriesId") if atype == "sonarr" else fobj.get("movieId")
        if sid:
            hp = f"/api/v3/history/series?seriesId={int(sid)}" if atype == "sonarr" else f"/api/v3/history/movie?movieId={int(sid)}"
            hist = http_pool.arr_req(atype, "GET", hp, timeout=12) or []
            out["recent_grabs"] = [{"sourceTitle": h.get("sourceTitle"), "eventType": h.get("eventType"), "date": str(h.get("date") or "")[:10]} for h in hist[:8] if h.get("sourceTitle")]
        return out
    except Exception as ex:
        return {"error": str(ex)[:180]}


def investigate_arr_show(atype, title, items, remap_info, seadex_groups, cache=None):
    # Multi-turn tool-calling research agent for ambiguous Arr Guard shows (Radarr, dup_same, S00, etc.)
    samples = [{"stage": x["stage"], "severity": x["severity"], "arr_file_id": x.get("arr_file_id"), "shoko_file_id": x.get("shoko_file_id"), "arr_thinks": x["target_label"], "shoko_truth": (x["actual_label"] or "")[:240], "reason": (x["reason"] or "")[:300], "measured_evidence": x.get("_evidence") or []} for x in items[:6]]
    sys_p = (
        "You are an expert anime library investigator with live read-only tools. Research BEFORE deciding.\n"
        "RULES:\n"
        "- NEVER guess or call something an 'ED2K duplicate' unless two copies of the same file actually exist.\n"
        "- RADARR mismatches: Shoko ED2K is a CRYPTOGRAPHIC FILE HASH — Shoko NEVER mis-identifies a file by title! If Shoko's matched movie has a DIFFERENT release year or different subtitle (e.g. 2018 Memory Snow vs 2019 Frozen Bond), the file on disk IS the wrong movie -> choose 'delete_blocklist_search'. Choose 'propose_override' ONLY when Radarr and Shoko refer to the EXACT SAME movie/year with a duplicate TMDB ID (e.g. Gunbuster 2006). NEVER choose 'dismiss_alt_order' for radarr.\n"
        "- dup_same: call inspect_shoko_files on the Shoko file IDs to compare resolution, codec, dual_audio, SeaDex & quality_score. If one copy is clearly inferior, choose 'delete_extra_dup' with delete_arr_file_id.\n"
        "- S00/post_hash mismatches: use inspect_arr_details(season=0) or inspect_arr_history to distinguish a wrong grab from an intentional special/alt-ordering.\n"
        "- Always finish by calling submit_plan with specific facts you verified."
    )
    user_p = f"SHOW: {title} ({atype}) | OPEN ALERTS: {len(items)}\nREMAP INFO: {json.dumps(remap_info, ensure_ascii=False)}\nSEADEX: {json.dumps(seadex_groups, ensure_ascii=False)}\nALERTS: {json.dumps(samples, ensure_ascii=False)}\nmeasured_evidence lists facts the app checked itself (runtimes, release name, Shoko link, target slot); trust them over guesses, and never propose a delete when it says 'not enough to delete'. Use tools to verify facts, then call submit_plan."
    msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}]
    result = None
    for turn in range(4):
        clients.wait_for_vram_budget()
        tools = [_INV_TOOLS[-1]] if turn == 3 else _INV_TOOLS
        if turn == 3:
            msgs.append({"role": "user", "content": "Final turn: call submit_plan now with your verified conclusion."})
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.1, "num_ctx": config.LLM_NUM_CTX, "num_predict": 450},
            "messages": msgs, "tools": tools,
        }, timeout=120)
        m = resp.get("message") or {}
        msgs.append(m)
        tcalls = m.get("tool_calls") or []
        if not tcalls:
            txt = (m.get("content") or "").strip()
            ij = txt.find("{")
            if ij >= 0:
                try:
                    j, _ = json.JSONDecoder().raw_decode(txt, ij)
                    if j.get("action"):
                        result = j
                        break
                except Exception:
                    pass
            continue
        for tc in tcalls:
            fn = (tc.get("function") or {}).get("name") or ""
            ra = (tc.get("function") or {}).get("arguments") or {}
            args = json.loads(ra) if isinstance(ra, str) else ra
            if fn == "submit_plan":
                result = args
                msgs.append({"role": "tool", "content": "recorded"})
                break
            elif fn == "inspect_arr_details":
                out = _tool_inspect_arr(atype, title, season=args.get("season"))
            elif fn == "inspect_shoko_files":
                fids = [int(x) for x in (args.get("file_ids") or [])[:4] if str(x).isdigit()]
                out = [inspect_shoko_file_quality(fid, cache=cache) for fid in fids]
            elif fn == "inspect_arr_history":
                out = _tool_inspect_history(atype, args.get("arr_file_id") or 0)
            elif fn == "search_anilist":
                out = clients.anilist_search(str(args.get("query") or ""), mappings.MAPPINGS, cache=cache)[:4]
            elif fn == "lookup_anime_db":
                out = animedb.describe(str(args.get("title") or ""))
            elif fn == "search_web":
                out = clients.searxng_search(str(args.get("query") or ""), mappings.MAPPINGS, cache=cache)[:4]
            else:
                out = {"error": f"Unknown tool {fn}"}
            msgs.append({"role": "tool", "content": json.dumps(out, ensure_ascii=False)[:2400]})
        if result:
            break
    return result


def _token_overlap(a, b):
    ta = {w for w in parser.norm_title(a).split() if len(w) >= 3}
    tb = {w for w in parser.norm_title(b).split() if len(w) >= 3}
    return 1.0 if (not ta or not tb) else len(ta & tb) / max(1, min(len(ta), len(tb)))


_SEED_LESSONS = [
    ("specials", "A Certain Scientific Railgun S00 'MMR: Much More Railgun', 'MMR II' ... 'MMR VI' (9-14 min)", "skip",
     "A numbered run of comedy bonus clips from the Blu-rays: gag shorts."),
    ("specials", "Sword Art Online S00 'Sword Art Offline 1-9', Overlord 'Pure Pure Pleiades' (11-13 min)", "skip",
     "Chibi gag shorts."),
    ("specials", "My Little Sister Can't Be This Cute S00 'Animated Commentary 1-15'; Vision of Escaflowne 'Club Escaflowne'", "skip",
     "Commentaries and cast shows."),
    ("specials", "Toilet-bound Hanako-kun S00 'After School Hanako-kun: ...' (8 parts, 10 min); Dimension W 'Rose's Counseling Room 1-5'", "skip",
     "Chibi comedy spin-off shorts and a numbered gag corner: gag shorts."),
    ("specials", "Spice and Wolf (2024) S00 'Wise Wolf Holo's Wacchi Channel #1-#26' (7-12 min); Dumbbells 'Silverman Gym Intense Training Course'", "skip",
     "A hosted corner or lesson segment in many numbered parts (talk, quiz, exercise), not a story: like a cast show."),
    ("specials", "Soul Eater S00 'Late Show 1-51' (25 min); BEATLESS 'What's BEATLESS'", "skip",
     "Rebroadcasts of TV episodes with bonus bits, and promotional introductions."),
    ("specials", "Rage of Bahamut 'Episode 6.5 Roundup'; Death Note 'Relight 1'; Fate/Zero 'Remix I'; Demon Slayer 'First Night'", "keep",
     "Recaps, compilation films and re-edits are collected: they count as part of the series."),
    ("specials", "91 Days S00 '91 Daze: [Episode 01-12]'; Baka and Test 'Spinout! Sore ga Bokura no Nichijou 1-6'", "skip",
     "Chibi gag shorts, despite 'Episode' in the title."),
    ("specials", "NANA S00 'Episode 21.5: Junko's Room'; Nadia 'The Nautilus Story I-III'; VOTOMS 'Vol. I: Stories of the A.T. VOTOMS'", "keep",
     "Recaps of the TV series: collected as part of it."),
    ("specials", "Mobile Suit Gundam: Iron-Blooded Orphans S00 'Urdr-Hunt: Path of the Little Challenger' (83 min)", "keep",
     "A compilation film of the Urdr-Hunt web series: compilations are collected."),
    ("specials", "Fate/Zero S00 'Please! Einzbern Consultation Room: Part 1-5'; I'm Dating a Dark Summoner 'Dating a Dark Summoner at a Themed Cafe ...'; Miss Ueno 'ScienceTV - Experiment 1-5'", "skip",
     "Numbered comedy bonus shorts in a chibi or skit style: gag shorts, even 10-16 minutes long."),
    ("specials", "Fullmetal Alchemist: Brotherhood S00 'Yet Another Man's Battlefield', 'The Blind Alchemist' (13-18 min)", "keep",
     "Story OVAs: short, but real episodes."),
    ("specials", "One-Punch Man S00 'The Shadow That Snuck Up Too Close', 'Genos and Amnesia' (12 min)", "keep",
     "Story OVAs bundled with the Blu-rays."),
    ("grab", "'Getter Robo Arc - S01E03' grabbed for 'Getter Robo' (1974) S01E03", "wrong",
     "Wrong SLOT, not wrong show: TVDB files Getter Robo Arc (2021) as Getter Robo S4, so the sequel's own 'S01E03' is S04E03. "
     "A sequel named release only fits the season that is that sequel (check the seasons' years and titles), never the original's season 1."),
    ("grab", "'Saint Seiya Omega - 17' grabbed for 'Saint Seiya' S09E17 'Omega: ...'", "right",
     "TVDB's Saint Seiya holds Omega as seasons 9-10 (their episode titles start 'Omega:'); AniDB and TMDB list Omega as its own show, that's expected."),
    ("grab", "'[nekotan] Space Battleship Yamato 2205 (BD 1080p)' grabbed for 'Star Blazers 2199' S03", "right",
     "Star Blazers 2199 on TVDB: S2 = 2202, S3 = 2205, S4 = 3199. The sequel number in the name matches the season."),
    ("grab", "'SAINT SEIYA Knights of the Zodiac S03E06 Absolute Zero' grabbed for 'Saint Seiya' (1986) S03E06 'Excalibur!'", "wrong",
     "Same franchise, different adaptation: the release's episode title doesn't match the target episode's title."),
    ("grab", "'Yamato yo Towa ni - Rebel 3199 - 03' grabbed for 'Star Blazers 2199' S04E03", "right",
     "TVDB keeps a franchise's sequels as later seasons of one show: Star Blazers 2199 holds 2202 (S2), 2205 (S3) and 3199 (S4). "
     "A sequel's name is right when the target is a later season that aired when the sequel did."),
    ("grab", "'Saint Seiya The Lost Canvas - 15' grabbed for 'Saint Seiya' S08E02 'The Lost Canvas: ...'", "right",
     "Saint Seiya's TVDB entry has Hades, The Lost Canvas, Omega, Soul of Gold and Saintia Sho as seasons 4-12: a spin-off name is "
     "right when the target season's episodes carry that name or aired with it."),
    ("grab", "'[Some-Stuffs] Pocket Monsters (2023) 152' (Japanese only) for a Pokémon episode on a dub-or-dual profile", "wrong",
     "When the profile asks for a dub or dual audio, a Japanese-only release is never acceptable, even as a stopgap."),
    ("grab", "'Ookiku Furikabutte - 02 (BD 1080P)' grabbed for 'Big Windup!' S01E02", "right",
     "The romaji title of the same show (Ookiku Furikabutte = Big Windup!) is the same show."),
    ("grab", "'meow meow - Kokoro Connect (2012) - S00E01' grabbed for 'Kokoro Connect' S00E01", "right",
     "Words before the show's name ('meow meow -', '[Group]') are the uploader's tag, not part of the title."),
    ("match", "'Solo Leveling (2024) - S00E01 - How to Get Stronger' (a recap special) linked to Episode 4 'I've Gotta Get Stronger'", "wrong",
     "Sharing a word or two with an episode's title doesn't make a file that episode: a special/recap (S00, short, different title) "
     "goes to the matching special (S/O type), never to a regular episode that already has a file."),
    ("match", "'Summer Pockets (2025) - S00E01 - Omnibus 01 Across the Seven Seas' linked to Episode 6 'Across the Seven Seas' (which already has a file)", "wrong",
     "An omnibus/recap compilation special (S00, 'Omnibus N', 'Recap', 'Digest', 'Soushuuhen') is named after the arc it sums up; it is not that "
     "episode. When AniDB has no matching special for it, answer matched=false: it stays unlinked, never a duplicate of a regular episode."),
    ("match", "a 2-minute file Sonarr filed as a special, whose hash Shoko identifies as 'Credits 3 - Opening 2'", "wrong",
     "Openings, endings and trailers (AniDB types C and T) are never an episode or a special; such a file in an episode slot is a wrong grab."),
]


def add_lesson(domain, example, verdict, why, source="review"):   # called from maintenance scripts, not by the app
    """Something the model got wrong (or a pattern it must know), kept so every later prompt in that domain sees it."""
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO llm_lessons (domain, example, verdict, why, source) VALUES (?,?,?,?,?)",
                  (domain, example[:400], verdict, why[:400], source))


_SEEDED = []


def _ensure_seed(c):
    if not _SEEDED:
        # seeds are kept in step with the code: a seed taken out or corrected here is gone from the store too
        keep = {(d, ex) for d, ex, _, _ in _SEED_LESSONS}
        for r in c.execute("SELECT id, domain, example FROM llm_lessons WHERE source='seed'").fetchall():
            if (r["domain"], r["example"]) not in keep:
                c.execute("DELETE FROM llm_lessons WHERE id=?", (r["id"],))
        for d, ex, v, why in _SEED_LESSONS:
            c.execute("INSERT OR REPLACE INTO llm_lessons (domain, example, verdict, why, source) VALUES (?,?,?,?, 'seed')", (d, ex, v, why))
        _SEEDED.append(1)


def lessons_for(domain, text, k=6):
    """The lessons most related to this case (shared title words), seeded ones included. -> prompt block or ''"""
    try:
        with db.db_conn() as c:
            _ensure_seed(c)
            rows = [dict(r) for r in c.execute("SELECT example, verdict, why FROM llm_lessons WHERE domain=? ORDER BY id DESC LIMIT 300", (domain,))]
    except Exception:
        return ""
    words = {w for w in parser.norm_title(text).split() if len(w) >= 3}
    scored = sorted(rows, key=lambda r: -len(words & {w for w in parser.norm_title(r["example"]).split() if len(w) >= 3}))
    picked = scored[:k]
    if not picked:
        return ""
    return "LESSONS FROM PAST DECISIONS (follow them):\n" + "\n".join(f"- {r['example']} -> {r['verdict'].upper()}: {r['why']}" for r in picked) + "\n"


def _lesson_hit(domain, text):
    """A lesson names this show: the guard asks the model even when the titles overlap well."""
    words = {w for w in parser.norm_title(text).split() if len(w) >= 4}
    try:
        with db.db_conn() as c:
            _ensure_seed(c)
            exs = [r["example"] for r in c.execute("SELECT example FROM llm_lessons WHERE domain=? AND verdict='wrong'", (domain,))]
    except Exception:
        return False
    return any(len(words & {w for w in parser.norm_title(e).split() if len(w) >= 4}) >= 2 for e in exs)


_RE_REL_TAIL = re.compile(r"(?i)\s*(?:\bS\d{1,2}(?:E\d{1,4})?\b|\s-\s\d{1,4}\b|\b(?:19|20)\d\d\b|\b\d{3,4}p\b|\[|\(|\bseason\b|\bbatch\b).*$")


def _extra_show_words(rel, title):
    """The show name a release carries has words the target's title doesn't ('Mazinger Z Infinity' for Mazinger Z,
    'Getter Robo Arc' for Getter Robo): another title of the franchise, or just a romaji/English name — the model
    is asked to tell which. -> bool"""
    name = _RE_REL_TAIL.sub("", re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", rel or ""))
    have = {w for w in parser.norm_title(title).split()}
    extra = [w for w in parser.norm_title(name).split() if len(w) >= 3 and not w.isdigit() and w not in have]
    return bool(extra)


_RE_EP_TAIL = re.compile(r"(?i)\bS\d{1,2}E\d{1,4}\b[\s._-]+(.+)$")
_RE_EP_TECH = re.compile(r"(?i)\b(?:\d{3,4}p|web[\s._-]?(?:dl|rip)|blu[\s._-]?ray|bd(?:rip)?|remux|hevc|avc|[xh][\s._]?26[45]|aac|ddp?|flac|"
                         r"opus|dual|multi|cr|nf|amzn|dsnp|vrv|repack|proper)\b.*$")


def _episode_title_fact(rel, episodes):
    """A small model misses that 'The Black Saints' isn't 'The Fearful Poseidon': give it the comparison as a fact."""
    m = _RE_EP_TAIL.search(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel or "").replace(".", " "))
    if not m or not episodes:
        return ""
    got = _RE_EP_TECH.sub("", m.group(1)).strip(" -_")
    gw = {w for w in parser.norm_title(got).split() if len(w) >= 3}
    if len(gw) < 2:
        return ""
    tw = set().union(*[{w for w in parser.norm_title(str(e.get("title") or "")).split() if len(w) >= 3} for e in episodes])
    stop = {"the", "and", "for", "with", "from", "that", "this", "you", "are", "was", "his", "her", "its", "into", "of"}
    shared = (gw & tw) - stop
    return (f"FACT: the torrent names its episode '{got}'; it shares {len(shared)} word(s) with the target episode title(s)"
            + (" — a different episode title, so this is another adaptation or another episode.\n" if not shared else ".\n"))


_RE_NAME_END = re.compile(r"\s*[\[(|]|\s+-?\s*(?:S\d{1,2}\b|Season\b|(?:19|20)\d\d\b|\d{3,4}p\b|(?:BD|DVD|WEB|Blu-?ray)\b)", re.I)


def _proved_by_name(arr_type, rel, names, years):
    """The release's own name, in front of its first tag, IS one of the target's known titles (and for a film its year is
    one of the film's): nothing for the model to judge. It refused 'Robot Carnival (1987)' for the film TMDB dates 1991,
    and 'Nana Maru San Batsu', the Japanese title of '7O3X Fastest Finger First'. -> bool"""
    t = re.sub(r"[._]", " ", re.sub(r"^\s*\[[^\]]*\]\s*", "", rel or "")).strip()
    core = parser.norm_title(_RE_NAME_END.split(t, maxsplit=1)[0])
    known, w = {parser.norm_title(n) for n in names if n} - {""}, core.split()
    # or two of them in a row: 'Save Me Lollipop -Mamotte! Lollipop_DVD_Dual Audio_Eng Subs_2003' (the year is a slip: 2006)
    both = arr_type == "sonarr" and any(len(a) >= 6 and len(b) >= 6 and a in known and b in known
                                        for i in range(1, len(w)) for a, b in [(" ".join(w[:i]), " ".join(w[i:]))])
    if len(core) < 6 or not (core in known or both):
        return False
    return arr_type == "sonarr" or parser.extract_source_year(rel) in years


def verify_suspicious_queue_grab(arr_type, rel, title, target_year=None, tlbl="", episodes=None, seasons=None, wait=True, known=None):
    # LLM Pre-Grab Semantic Guard: catch wrong movies / S00 specials / low-overlap grabs while downloading
    ckey = (arr_type, rel[:140], tlbl[:80])
    with _QUEUE_LLM_LOCK:
        if ckey in _QUEUE_LLM_CACHE:
            return _QUEUE_LLM_CACHE[ckey]
    is_s00 = bool(episodes and any(int(e.get("season") or 0) == 0 for e in episodes))
    if is_s00 and len(episodes) == 1:
        # the special's own title in the release name is that special ('City Hunter Movie-Shinjuku Private Eyes 2019'
        # for S00E07 'Shinjuku Private Eyes'); the model once read S00E07 as 'Season 1 Episode 7' and blocked it
        et = parser.norm_title(episodes[0].get("title") or "")
        rn = parser.norm_title(rel)
        if len(et) >= 8 and (f" {et} " in f" {rn} " or parser.titles_genuinely_match(episodes[0].get("title") or "", rel)):
            return "", ""
    if not ((arr_type == "radarr") or is_s00 or (_token_overlap(rel, title) < 0.45) or _lesson_hit("grab", f"{rel} {title}")
            or _extra_show_words(rel, title)):
        return "", ""
    names, years = [], set()
    try:
        names, years = known() if known else ([], set())   # looked up only for what would go to the model
    except Exception:
        pass
    if not is_s00 and _proved_by_name(arr_type, rel, names, years):
        return "", ""
    res = ("", "")
    if not wait:
        try:
            if clients.check_jellyfin_vram(force=False)[0] >= config.VRAM_PAUSE_MB:
                return "", ""   # the GPU is Jellyfin's right now: no verdict (not cached), asked again later
        except Exception:
            pass
    try:
        clients.wait_for_vram_budget()
        al_hits = clients.anilist_search(title, mappings.MAPPINGS)[:3] if arr_type == "radarr" else []
        prompt = (
            "You are a pre-import anime download guard. Decide if this torrent release ACTUALLY matches the target Sonarr/Radarr slot.\n"
            "Flag match=false ONLY when strongly sure it is the WRONG movie/OVA/special/show (e.g. Memory Snow grabbed for Frozen Bond, recap/PV instead of movie).\n"
            "Allow Japanese/romaji titles, fansub tags, Dual Audio, BD/WEB tags.\n"
            "A sequel, remake, spin-off or film of the franchise (extra words in the show name: Arc, Infinity, Kai, Crisis, "
            "a different number, 'The Movie') is the WRONG show for the original series' episode - UNLESS the target slot is a later "
            "season of the same TVDB show that is that sequel (see TARGET SHOW'S SEASONS: years and episode titles tell).\n"
            "If the torrent name carries an episode title, compare it with TARGET EPISODE TITLES: if they share no meaning "
            "(different words, different events), it is another adaptation or another episode -> match=false.\n"
            + lessons_for("grab", f"{rel} {title}") +
            "Slot labels: S00Exx is the SPECIALS season (films, OVAs, specials), never Season 1; S01E07 is Season 1 Episode 7.\n"
                        f"APP: {arr_type} | TARGET: {title} ({target_year or '?'}) | SLOT: {tlbl}\n"
            + (f"THE TARGET IS ALSO KNOWN AS: {'; '.join(names[:12])}\n" if len(names) > 1 else "")
            + (f"THE TARGET FILM WAS RELEASED IN: {', '.join(map(str, sorted(years)))} (any of these years is right)\n" if len(years) > 1 else "")
            + (f"TARGET EPISODE TITLES: {'; '.join(str(e.get('title') or '') for e in (episodes or [])[:4])}\n" if episodes else "")
            + _episode_title_fact(rel, episodes)
            + (f"TARGET SHOW'S SEASONS ON TVDB (a later season can be a sequel/spin-off under its own name): {seasons}\n" if seasons else "")
            + f"TORRENT: {rel}\nANILIST: {json.dumps(al_hits, ensure_ascii=False)[:800]}\n"
            'Respond ONLY with JSON: {"match": true|false, "confidence": 0-100, "reason": "1 concise sentence"}'
        )
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.05, "num_ctx": config.LLM_NUM_CTX, "num_predict": 180},
            "messages": [{"role": "user", "content": prompt}],
        }, timeout=60)
        txt = ((resp.get("message") or {}).get("content") or "").strip()
        ij = txt.find("{")
        if ij >= 0:
            j, _ = json.JSONDecoder().raw_decode(txt, ij)
            conf = int(j.get("confidence") or 0)
            if j.get("match") is False and conf >= 85:
                # a 95%+ verdict that rests on a measured fact (the release names a different episode title) is as
                # sure as a rule: blocklisted before it's imported, not just flagged
                fact_bad = "a different episode title" in _episode_title_fact(rel, episodes)
                sev = "blatant" if (conf >= 95 and (arr_type == "radarr" or fact_bad)) else "warn"
                res = (sev, f"AI Semantic Guard ({conf}%): {str(j.get('reason') or 'Release mismatches target')[:220]}")
    except Exception as ex:
        print(f"[WARN] Queue LLM semantic guard skipped: {ex}")
    with _QUEUE_LLM_LOCK:
        if len(_QUEUE_LLM_CACHE) > 300:
            _QUEUE_LLM_CACHE.clear()
        _QUEUE_LLM_CACHE[ckey] = res
    return res


def suggest_overrides_from_history():
    with db.db_conn() as c:
        fb = [dict(r) for r in c.execute("SELECT action, rel_path, prev_series, prev_episode, prev_source, new_series, new_episode FROM feedback_log ORDER BY id DESC LIMIT 30").fetchall()]
        alt = [dict(r) for r in c.execute("SELECT title, arr_type, COUNT(*) as cnt, MIN(reason) as sample FROM arr_audits WHERE status='alt_order' GROUP BY title, arr_type ORDER BY cnt DESC LIMIT 20").fetchall()]
        existing = [dict(r) for r in c.execute("SELECT rule_type, title, tvdb_id, season, anidb_id, ep_offset FROM overrides").fetchall()]
    if not fb and not alt:
        return []
    clients.wait_for_vram_budget()
    prompt = (
        "Propose concrete, non-duplicate Override rules from human Undo/Pick corrections & ALT_ORDER shows.\n"
        "- 'ignore_audit': skip Arr Audit for intentional TVDB-vs-AniDB alt-ordering shows (title, note).\n"
        "- 'map_series': map TVDB season -> AniDB ID + offset (ONLY if tvdb_id & anidb_id are known).\n"
        f"EXISTING: {json.dumps(existing, ensure_ascii=False)}\nALT_ORDER: {json.dumps(alt, ensure_ascii=False)}\nFEEDBACK: {json.dumps(fb[:15], ensure_ascii=False)}\n"
        'Respond ONLY with JSON: {"suggestions":[{"rule_type":"ignore_audit"|"map_series","title":"...","tvdb_id":null,"season":null,"anidb_id":null,"ep_offset":0,"note":"1 concise sentence"}]}'
    )
    out = []
    try:
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.1, "num_ctx": config.LLM_NUM_CTX, "num_predict": 700},
            "messages": [{"role": "user", "content": prompt}],
        }, timeout=90)
        txt = ((resp.get("message") or {}).get("content") or "").strip()
        ij = txt.find("{")
        if ij >= 0:
            j, _ = json.JSONDecoder().raw_decode(txt, ij)
            exist_t = {(e["rule_type"], (e.get("title") or "").lower()) for e in existing}
            for s in (j.get("suggestions") or [])[:10]:
                rt, t = str(s.get("rule_type") or ""), str(s.get("title") or "").strip()
                if rt not in ("ignore_audit", "map_series") or not t or (rt, t.lower()) in exist_t:
                    continue
                if rt == "map_series" and not (s.get("tvdb_id") and s.get("anidb_id")):
                    continue
                out.append({"rule_type": rt, "title": t, "tvdb_id": s.get("tvdb_id"), "season": s.get("season"), "anidb_id": s.get("anidb_id"), "ep_offset": int(s.get("ep_offset") or 0), "note": str(s.get("note") or "")[:200]})
    finally:
        clients.unload_ollama()
    return out


def generate_library_triage(debug_report):
    slim = {
        "version": (debug_report.get("meta") or {}).get("version"),
        "health": debug_report.get("system_health"),
        "perf": {k: v for k, v in (debug_report.get("performance") or {}).items() if k != "recent_scans"},
        "human_overrides": (debug_report.get("human_overrides") or [])[:10],
        "overrides": debug_report.get("overrides") or [],
        "arr_counts": (debug_report.get("arr_audit") or {}).get("counts"),
        "open_shows": ((debug_report.get("arr_audit") or {}).get("by_show") or [])[:25],
        "proposed_tasks": [t for t in ((debug_report.get("arr_audit") or {}).get("ai_tasks") or []) if t.get("status") == "proposed"][:25],
    }
    clients.wait_for_vram_budget()
    prompt = (
        "You are an expert anime media server engineer reviewing this Shoko AI Matcher Debug Report.\n"
        "Write a crisp, plain-text Triage Digest with 4 short sections:\n"
        "1. PRIORITY ACTIONS (exact top duplicates/remaps/wrong movies)\n"
        "2. RECURRING PATTERNS & OVERRIDES (from human_overrides & alt-order shows)\n"
        "3. QUALITY / RELEASE GROUP NOTES (bad grabs, early releases, metadata drift)\n"
        "4. PERFORMANCE & HEALTH (AI latency, cache hit rate, RAM/DB)\n"
        f"DATA: {json.dumps(slim, ensure_ascii=False)[:9000]}"
    )
    try:
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.2, "num_ctx": config.LLM_NUM_CTX, "num_predict": 800},
            "messages": [{"role": "user", "content": prompt}],
        }, timeout=120)
        return ((resp.get("message") or {}).get("content") or "No triage output.").strip()
    finally:
        clients.unload_ollama()
