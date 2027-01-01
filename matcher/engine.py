"""Core matcher engine: AniBridge Pass 1 deterministic + Qwen AI Agent Pass 2 + Dynamic Webhook Waiter + Debug Report."""
import datetime
import json
import os
import re
import threading
import time
import urllib.parse

from . import animedb, audit, clients, config, db, http_pool, jobs, llm_agent, mappings, parser, telemetry

_wh_lock = threading.Lock()
_wh_state = {"thread": None, "files": {}, "label": "arr", "last_ts": 0.0, "fallback_wait": config.WEBHOOK_DELAY_SEC, "queued": False}


def gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=None):
    local_series, seen_sid = [], set()
    id_verified, seen_vid = [], set()
    global_unadded, seen_gaid = [], set()
    anilist_hits = []

    def add_local(s, verified=True, front=False):
        if s and s.get("series_id"):
            sid = s["series_id"]
            if sid not in seen_sid:
                seen_sid.add(sid)
                local_series.insert(0, s) if front else local_series.append(s)
            elif front:
                local_series[:] = [x for x in local_series if x["series_id"] != sid]
                local_series.insert(0, s)
            if verified:
                if sid not in seen_vid:
                    seen_vid.add(sid)
                    id_verified.insert(0, s) if front else id_verified.append(s)
                elif front:
                    id_verified[:] = [x for x in id_verified if x["series_id"] != sid]
                    id_verified.insert(0, s)

    def add_global(aid, title="", atype="Unknown", start_date=None, eps_count=None):
        if aid and int(aid) not in seen_gaid:
            seen_gaid.add(int(aid))
            global_unadded.append({"anidb_id": int(aid), "title": title, "type": atype, "start_date": start_date, "episodes": eps_count})

    for s in clients.shoko_by_folder(parser.get_parent_folder(rel_path), cache=cache):
        add_local(s, verified=True)

    if arr_hint and arr_hint.get("tmdb_id"):
        for s in clients.shoko_by_tmdb(arr_hint.get("media_type", "show"), arr_hint["tmdb_id"], cache=cache):
            add_local(s, verified=True)

    tvdb = (arr_hint or {}).get("tvdb_id") or path_ids.get("tvdb_id")
    tmdb = (arr_hint or {}).get("tmdb_id") or path_ids.get("tmdb_id")
    imdb = (arr_hint or {}).get("imdb_id") or path_ids.get("imdb_id")
    mtype = (arr_hint or {}).get("media_type", "show")
    src_ids = parser.extract_path_ids(f"{(arr_hint or {}).get('original_file_path') or ''} {(arr_hint or {}).get('torrent_name') or ''}")
    aids = (
        ([path_ids["anidb_id"]] if path_ids.get("anidb_id") else [])
        + ([src_ids["anidb_id"]] if src_ids.get("anidb_id") else [])
        + mapping_idx.lookup(tvdb_id=tvdb or src_ids.get("tvdb_id"), tmdb_id=tmdb or src_ids.get("tmdb_id"), imdb_id=imdb or src_ids.get("imdb_id"), media_type=mtype)
    )
    for aid in aids:
        s = clients.shoko_by_anidb(aid, cache=cache)
        if s:
            add_local(s, verified=True)
        else:
            add_global(aid, title="(from AniBridge/Anime-IDs)")

    s_num, _, _ = parser.extract_ep_hint(filename)
    ep_sub = parser.extract_filename_ep_title(filename)
    arr_eps = (arr_hint or {}).get("episodes") or []
    arr_ep_t = arr_eps[0].get("title") if arr_eps else ""
    q = parser.clean_query(rel_path)

    if s_num == 0:
        for sq in [x for x in (ep_sub, arr_ep_t) if x]:
            for s in clients.shoko_search_series(sq, local_only=True, cache=cache):
                add_local(s, verified=False)
            for g in clients.shoko_search_series(sq, local_only=False, cache=cache)[:8]:
                if not g.get("shoko_id"):
                    add_global(g["anidb_id"], g["title"], g["type"])

        arr_s00_dt = parser.parse_date(arr_eps[0].get("air_date")) if arr_eps else None
        al_queries = []
        for raw_t in (arr_ep_t, ep_sub):
            if not raw_t:
                continue
            al_queries.append(raw_t)
            if q and q.lower() not in raw_t.lower():
                al_queries.append(f"{q} {raw_t}")
        if q:
            al_queries.append(q)
        seen_aq, year_matched_aid = set(), False
        for aq in al_queries:
            if aq.lower() in seen_aq or len(seen_aq) >= 3:
                continue
            seen_aq.add(aq.lower())
            for m in clients.anilist_search(aq, mapping_idx, cache=cache)[:5]:
                anilist_hits.append(m)
                sdt = parser.parse_date(m.get("start_date"))
                yr_ok = (not arr_s00_dt) or (sdt and abs(sdt.year - arr_s00_dt.year) <= 1)
                for aid in m.get("anidb_ids") or []:
                    if yr_ok:
                        year_matched_aid = True
                    s = clients.shoko_by_anidb(aid, cache=cache)
                    if s:
                        add_local(s, verified=True, front=yr_ok)
                    else:
                        add_global(aid, m.get("title_english") or m.get("title_romaji") or aq, m.get("format") or "AniList", m.get("start_date"), m.get("episodes"))
        if not year_matched_aid and (ep_sub or arr_ep_t):
            for raw_sx in (arr_ep_t, ep_sub):
                if not raw_sx:
                    continue
                # the offline anime database first: an exact title/synonym gives the AniDB id without a web search
                offline = [h for h in animedb.lookup_title(raw_sx) if h.get("anidb_id")]
                for h in offline[:3]:
                    s = clients.shoko_by_anidb(h["anidb_id"], cache=cache)
                    if s:
                        add_local(s, verified=True, front=True)
                    else:
                        add_global(h["anidb_id"], h.get("title") or raw_sx, f"anime-offline-db {h.get('type') or ''}".strip(), None, h.get("episodes"))
                if offline:
                    continue
                for r in clients.searxng_search(f"{raw_sx} myanimelist", mapping_idx, cache=cache)[:4]:
                    for aid in r.get("anidb_ids") or []:
                        s = clients.shoko_by_anidb(aid, cache=cache)
                        if s:
                            add_local(s, verified=True, front=True)
                        else:
                            add_global(aid, r.get("title") or raw_sx, "SearXNG")

    if arr_hint and arr_hint.get("arr_warning"):
        for raw_src in (os.path.basename(str(arr_hint.get("original_file_path") or "").replace("\\", "/")), arr_hint.get("torrent_name") or ""):
            sq_src = parser.clean_query(raw_src)
            if sq_src and sq_src.lower() != q.lower():
                for s in clients.shoko_search_series(sq_src, local_only=True, cache=cache):
                    add_local(s, verified=False, front=True)
                for g in clients.shoko_search_series(sq_src, local_only=False, cache=cache)[:6]:
                    if not g.get("shoko_id"):
                        add_global(g["anidb_id"], g["title"], g["type"])

    need_fuzzy = (len(id_verified) == 0) or (s_num != 1) or bool((arr_hint or {}).get("arr_warning"))
    if need_fuzzy:
        if len(local_series) < 3:
            for s in clients.shoko_search_series(q, local_only=True, cache=cache):
                add_local(s, verified=False)
        for g in clients.shoko_search_series(q, local_only=False, cache=cache)[:8]:
            if not g.get("shoko_id"):
                add_global(g["anidb_id"], g["title"], g["type"])
        if arr_hint and arr_hint.get("title") and arr_hint["title"].lower() != q.lower():
            for g in clients.shoko_search_series(arr_hint["title"], local_only=False, cache=cache)[:6]:
                if not g.get("shoko_id"):
                    add_global(g["anidb_id"], g["title"], g["type"])

    for s in list(id_verified)[:4]:
        if s.get("anidb_id"):
            for rel in clients.shoko_related_anidb(s["anidb_id"], cache=cache):
                if rel.get("shoko_id"):
                    add_local({"series_id": int(rel["shoko_id"]), "name": rel["title"], "anidb_id": rel["anidb_id"]}, verified=True)
                elif rel.get("anidb_id"):
                    add_global(rel["anidb_id"], rel.get("title", ""), rel.get("type", "Unknown"))

    return local_series[:25], id_verified[:25], global_unadded[:30], anilist_hits[:8]


def path_hint(rel_path, filename, path_ids):
    """A stand-in for the Sonarr/Radarr hint when the *arrs don't know a file yet (import lag, manual copy):
    the folder's [tvdb-…]/[tmdb-…]/[imdb-…] tag plus the filename's SxxEyy. Only the exact ID mappings
    (AniBridge / your overrides) can use it, so it never guesses."""
    p = parser.parse_anime_filename(filename)
    if p["season"] is not None and p["episode"] is not None and (path_ids.get("tvdb_id") or path_ids.get("tmdb_id")):
        if p["ep_end"]:
            return None
        return {"media_type": "show", "tvdb_id": path_ids.get("tvdb_id"), "tmdb_id": path_ids.get("tmdb_id"), "imdb_id": path_ids.get("imdb_id"),
                "episodes": [{"season": p["season"], "episode": p["episode"], "absolute": p["absolute"]}], "path_hint": True}
    return None


def try_path_match(rel_path, filename, path_ids, mapping_idx, cache=None):
    """Exact AniDB episode from the folder ID + SxxEyy through the ID mappings; never auto-imports."""
    hint = path_hint(rel_path, filename, path_ids)
    if not hint:
        return None
    aep = hint["episodes"][0]
    coords = mapping_idx.resolve_episode(tvdb_id=hint["tvdb_id"], tmdb_id=hint["tmdb_id"], imdb_id=hint["imdb_id"],
                                         season=aep["season"], episode=aep["episode"], media_type="show")
    if len(coords) != 1:
        return None
    aid, etype, ep_nums, src_lbl = coords[0]
    s_obj = clients.shoko_by_anidb(aid, cache=cache)
    if not s_obj:
        return None
    eps = clients.shoko_list_episodes(s_obj["series_id"], ep_type=etype, cache=cache)
    hit = [e for e in eps if e["number"] in ep_nums and not e["has_file"]]
    if len(hit) != len(ep_nums) or not hit:
        return None
    lbl = " + ".join(f"{e['type']} {e['number']} - {e['title']}".strip(" -") for e in hit)
    return {"series_id": s_obj["series_id"], "series_name": s_obj.get("name"), "episode_ids": [e["episode_id"] for e in hit],
            "anidb_id": None, "range_start": None, "range_end": None, "episode_label": lbl, "confidence": 90,
            "source": "Path IDs", "meta_flag": "",
            "reason": f"Not in Sonarr/Radarr yet: folder ID + S{aep['season']:02d}E{aep['episode']:02d} map exactly to AniDB #{aid} ({src_lbl})"}


def _check_runtime_flag(mi, ep_dur_min):
    dur = (mi or {}).get("duration_min")
    if isinstance(dur, (int, float)) and isinstance(ep_dur_min, (int, float)) and ep_dur_min >= 10:
        ratio = dur / ep_dur_min
        if ratio > 1.75:
            return f"Runtime {dur}m is {ratio:.1f}x expected {ep_dur_min}m (possible double episode/movie)"
        if ratio < 0.45:
            return f"Runtime {dur}m is much shorter than expected {ep_dur_min}m (possible recap/extra)"
    if isinstance(dur, (int, float)) and isinstance(ep_dur_min, (int, float)) and 0 < ep_dur_min < 10 and dur >= 2.5 * ep_dur_min and dur - ep_dur_min >= 6:
        return f"Runtime {dur}m is {dur / ep_dur_min:.1f}x expected {ep_dur_min}m (another, longer episode)"   # IGPX of 23 minutes as its 5-minute forerunner
    return ""


def _pair_hint(sid, eids, valid_eps, ep_len, mi):
    """The file is as long as the chosen episode and its neighbour together (TenPuru's two specials, one 24-minute file). -> text"""
    d = float((mi or {}).get("duration_min") or 0)
    lab = lambda k: re.match(r"(\w+) (\d+)\b", str(valid_eps[k][1] or ""))
    if len(eids) != 1 or not d or (sid, eids[0]) not in valid_eps or not lab((sid, eids[0])):
        return ""
    kind, n = lab((sid, eids[0])).groups()
    mine = float(ep_len.get((sid, eids[0])) or 0)
    for k in valid_eps:
        m = lab(k) if k[0] == sid else None
        if m and mine and m.group(1) == kind and abs(int(m.group(2)) - int(n)) == 1 and ep_len.get(k) and abs(mine + float(ep_len[k]) - d) <= max(1.0, 0.08 * d):
            return f" The file is as long as episode_ids {sorted([eids[0], k[1]])} together ({valid_eps[(sid, eids[0])][1]} and {valid_eps[k][1]}): if it holds both, submit both."
    return ""


def _self_doubt(match, arr_hint, mi, rel_path, cache=None):
    """A match that would be linked without anyone looking, though something else speaks against it. -> the match with '_alarms', or None"""
    if not match or match.get("meta_flag") not in (None, "", "early_release") or int(match.get("confidence") or 0) < 98:
        return None
    from . import selfdoubt
    why = selfdoubt.look(match, arr_hint, mi, rel_path.replace("\\", "/").strip("/").split("/")[0], cache)
    return dict(match, _alarms=why) if why else None


def _doubtful(match, arr_hint):
    """A special or film the rules placed against their own warning (its length doesn't fit): the AI looks at it as well. In the library
    exam it corrected three of the seven such matches that were wrong, and none of the right ones. -> bool"""
    if not match or match.get("meta_flag") != "wrong_metadata" or not match.get("episode_ids") or int(match.get("confidence") or 0) > 90 or not arr_hint:
        return False
    eps = arr_hint.get("episodes") or []
    return arr_hint.get("arr") == "radarr" or bool(eps and int(eps[0].get("season") or 0) == 0)


def _second_opinion(rules, ai):
    """rules: the doubtful match, ai: what the AI found alone. Another answer the AI is sure of and has no warning about wins, and waits
    for you with both named; anything else leaves the rules' match as it was. -> match"""
    new = sorted(int(x) for x in ai.get("episode_ids") or [])
    why = rules.get("_alarms")
    if why:
        rules = {k: v for k, v in rules.items() if k != "_alarms"}
        sure = new and int(ai.get("confidence") or 0) >= 95 and ai.get("meta_flag") != "wrong_metadata"
        from . import selfdoubt
        same = new == sorted(int(x) for x in rules["episode_ids"])
        if sure and same and not any(selfdoubt.HARD in w for w in why):
            return dict(rules, reason=f"{rules.get('reason') or ''} [Checked by the AI too, because {'; '.join(why)}]")
        if new and not same and int(ai.get("confidence") or 0) >= 60:      # its answer is the better suggestion, sure or not (13 of 14 in the exam)
            return dict(ai, confidence=min(95 if sure else 80, int(ai.get("confidence") or 0)), reason=f"{ai.get('reason') or ''} [WARN: the rules had {rules.get('series_name')} | {rules.get('episode_label')}, but {'; '.join(why)}]")
        return dict(rules, confidence=80, meta_flag="wrong_metadata", reason=f"{rules.get('reason') or ''} [WARN: {'; '.join(why)}; the AI didn't confirm it]")
    if not new or new == sorted(int(x) for x in rules["episode_ids"]) or int(ai.get("confidence") or 0) < 95 or ai.get("meta_flag") == "wrong_metadata":
        return rules
    return dict(ai, reason=f"{ai.get('reason') or ''} [WARN: the rules had {rules.get('series_name')} | {rules.get('episode_label')}, whose length doesn't fit]")


def _ep_line(e):
    """An episode as the AI reads it. The length is what tells a special from its 2-minute promos."""
    d = e.get("duration_min")
    return (f"{e['episode_id']}|{e['type'][:1]}{e['number']}|{e['title']}|{e['air_date']}|" + (f"{float(d):.0f}min|" if d else "")
            + ("HAS_FILE" if e.get("has_file") else "EMPTY"))


def _length_fits(minutes, listed):
    """AniDB's length, rounded to minutes or to five, could be this file's. -> bool"""
    a, b = float(minutes or 0), float(listed or 0)
    return bool(a and b and abs(a - b) <= (1.1 if b < 13 else max(2.6, 0.08 * b)))


def _likeness(a, b):
    """How much of the shorter title is in the other, plurals and possessives aside: 'Solomons Holiday Prequel' and 'Solomon Holiday
    (Part 1)' -> 1.0"""
    small = {"the", "and", "part", "episode", "special", "for", "with"}
    words = lambda t: {re.sub(r"s$", "", w) for w in re.findall(r"[a-z0-9]{3,}", re.sub(r"'s\b|'", "", str(t or "").lower().replace("\u2019", "'"))) if w not in small}
    x, y = words(a), words(b)
    return len(x & y) / min(len(x), len(y)) if x and y else 0.0


def _part_runs(eps, minutes):
    """Short episodes that are one thing in parts and together as long as the file: 'Amuro Can't Go Home (1)' to '(4)' in one file
    of 2.6 minutes. -> [[episode]]"""
    runs = {}
    for e in eps:
        m = re.match(r"(.{4,}?)[\s:,-]*(?:\(\s*\d+\s*\)|(?:part|pt\.?|episode)\s*\d+\)?)\s*$", str(e.get("title") or ""), re.I)
        if m:
            runs.setdefault((e.get("type"), m[1].lower()), []).append(e)
    return [r for r in runs.values() if 2 <= len(r) <= 8 and all(x.get("duration_min") for x in r)
            and (_length_fits(minutes, sum(float(x["duration_min"]) for x in r)) or len({round(float(x["duration_min"]), 1) for x in r}) == 1 and _length_fits(minutes, r[0]["duration_min"]))]


def _close_to_file(lists, title, minutes, most=10):
    """What a special could be, out of every episode, special and trailer of the show and its relatives: like its title or as long as
    the file. The list the AI got stopped at the first few specials, and it answered that the one it looked for doesn't exist.
    lists: [(series id, [episode])] -> [(series id, [episodes], why)]"""
    out = []
    for sid, eps in lists:
        for run in _part_runs(eps, minutes):
            like = _likeness(title, run[0].get("title"))
            if like >= 0.5:
                out.append((1.5 + like, sid, run, "parts of one thing, together in this file"))
        for e in eps:
            like, fits = _likeness(title, e.get("title")), _length_fits(minutes, e.get("duration_min"))
            if like >= 0.5 or (fits and e.get("type") in ("Special", "Other")):
                out.append((like + (0.6 if fits else 0), sid, [e], " and ".join(w for w, ok in (("title", like >= 0.5), ("length", fits)) if ok)))
    out.sort(key=lambda x: -x[0])
    return [x[1:] for x in out[:most]]


def _short_and_off(mi, listed):
    """A special of a few minutes and a file of another length: My-HiME's 1:25 and 4:16 lay in each other's slots. -> warning or ''"""
    dur, want = float((mi or {}).get("duration_min") or 0), float(listed or 0)
    if dur and 0 < want < 10 and abs(dur - want) >= 1.2 and not 0.6 <= dur / want <= 1.7:
        return f"Runtime {dur:.1f}m for a special of {want:.0f}m"
    return ""


def _double_finale(all_eps, e, arr_eps, mi):
    """The last episode of a season, aired this very day, twice as long: a one-hour finale ('The Detective Is Already Dead' S2 E13,
    47 minutes). AniDB lists it with the usual length until someone corrects it. -> bool"""
    reg = [int(x.get("number") or 0) for x in all_eps if x.get("type") == "Episode"]
    a, b = parser.parse_date(e.get("air_date")), parser.parse_date((arr_eps or [{}])[0].get("air_date"))
    dur, want = float((mi or {}).get("duration_min") or 0), float(e.get("duration_min") or 0)
    return bool(len(arr_eps or []) == 1 and len(reg) >= 6 and int(e.get("number") or 0) == max(reg) and a and b and abs((a - b).days) <= 1 and want and 1.7 <= dur / want <= 2.3)


def _unmatched_to_retry(hours=20):
    """Pending files nothing was found for, decided 20+ hours ago: tried again once a day, because AniDB gets a new weekly
    episode a day or two after it aired ('Dark Machine' 11 waited for a click). A file the model gave no answer for (it is
    slow while the server copies files) after an hour. -> {file_id}"""
    with db.db_conn() as c:
        return {int(r[0]) for r in c.execute("SELECT file_id FROM proposals WHERE status='pending' AND COALESCE(episode_ids_json,'[]') IN ('','[]') "
                                             "AND episode_id IS NULL AND (updated_at < datetime('now', ?) OR (reason LIKE 'Agent error%' AND updated_at < datetime('now', '-1 hours'))) "
                                             "ORDER BY updated_at LIMIT 10", (f"-{int(hours)} hours",))}


def _refresh_stale_anidb(arr_hint, id_verified, cache=None):
    """Shoko keeps the AniDB page it read when the show was added: Aldnoah.Zero's 2025 special 'Fragment of Rain' was on
    AniDB for months but not in Shoko, so its file could never match. Before the model is asked about a special, the
    show's own entries (4 at most) are read from AniDB again, each at most once in 14 days. -> True when any was"""
    eps = (arr_hint or {}).get("episodes") or []
    if not eps:
        return False
    now, did, every = int(time.time()), False, 14 * 86400
    if eps[0].get("season") != 0 or len(eps) != 1:
        # a weekly episode is on AniDB a day or two before Shoko looks again ('Dark Machine' 11 of a show Shoko knew 10 of)
        d = parser.parse_date(eps[0].get("air_date"))
        if not d or not -3 <= (time.time() - time.mktime(d.timetuple())) / 86400 <= 30:
            return False
        every = 20 * 3600
    for s in id_verified[:4]:
        aid = s.get("anidb_id")
        if not aid:
            continue
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS anidb_refreshed (anidb_id INTEGER PRIMARY KEY, at INTEGER NOT NULL)")
            r = c.execute("SELECT at FROM anidb_refreshed WHERE anidb_id=?", (int(aid),)).fetchone()
            if r and now - r[0] < every:
                continue
            c.execute("INSERT OR REPLACE INTO anidb_refreshed VALUES (?,?)", (int(aid), now))
        try:
            http_pool.shoko_req("POST", f"/api/v3/Series/AniDB/{int(aid)}/Refresh?force=true&immediate=true", timeout=60)
            did = True
            if cache:
                cache.invalidate_series(s["series_id"])
                cache.invalidate_anidb(aid)
        except Exception as ex:
            print(f"[WARN] AniDB refresh #{aid}: {str(ex)[:120]}")
            with db.db_conn() as c:   # it wasn't read: again in an hour, not in 14 days
                c.execute("UPDATE anidb_refreshed SET at=? WHERE anidb_id=?", (now - every + 3600, int(aid)))
    return did


def _whole_of_parts(all_eps, matched, mi):
    """The mapping names 'Part 1 of 2' but the file is as long as the whole special, which AniDB lists too (Yawara's 92-minute
    Atlanta special). -> that episode or None"""
    dur = float((mi or {}).get("duration_min") or 0)
    if not dur or not matched or not all(re.match(r"part \d+ of \d+$", parser.norm_title(e.get("title"))) for e in matched):
        return None
    if dur < 1.75 * sum(float(e.get("duration_min") or 0) for e in matched):
        return None
    hit = [e for e in all_eps if e not in matched and abs(float(e.get("duration_min") or 0) - dur) <= 0.05 * dur]
    return hit[0] if len(hit) == 1 else None


def _segments_of_film(eps, mi):
    dur = float((mi or {}).get("duration_min") or 0)
    total = sum(float(e.get("duration_min") or 0) for e in eps)
    return bool(dur and 2 <= len(eps) <= 12 and all(float(e.get("duration_min") or 0) > 0 for e in eps)   # 'Movie 2', announced, has none
                and not any(e.get("has_file") for e in eps) and abs(total - dur) <= 0.1 * dur)


def _film_in_stories(s, eps, arr_hint):
    """An anthology AniDB lists by its stories: 'Neo Tokyo' is Labyrinth, Running Man and Construction Cancellation Order."""
    return {"series_id": s["series_id"], "series_name": s["name"], "episode_ids": [e["episode_id"] for e in eps],
            "anidb_id": None, "range_start": None, "range_end": None, "episode_label": " + ".join(f"Episode {e['number']} - {e['title']}" for e in eps),
            "confidence": 99, "source": "IDs+Arr", "meta_flag": "",
            "reason": f"Film in {len(eps)} stories on AniDB, together as long as the file, via {arr_hint.get('arr')} (TMDB #{arr_hint.get('tmdb_id')})"}


def _special_of_own_entry(arr_hint, day, mi, cache=None):
    """TheTVDB files other anime as specials of the show ('Magi: Sinbad no Bouken' OVA 2 is Magi S00E15, the 2016 film is
    Assassination Classroom S00E15) and no mapping lists them. Entries related to the show, from that year, that Shoko doesn't
    know yet are added; one episode of that very day and length is the file. -> (series, episode) or None"""
    tvdb, dur = arr_hint.get("tvdb_id"), float((mi or {}).get("duration_min") or 0)
    if not tvdb or not dur:
        return None
    own, cand = [int(a) for a in mappings.MAPPINGS.lookup(tvdb_id=int(tvdb))], []
    for a in own:
        cand += [a] + [int(r["anidb"]) for r in (animedb.by_id(anidb_id=a) or {}).get("related") or [] if r.get("anidb")]
    hits, added = [], 0
    for a in dict.fromkeys(cand):
        d = animedb.by_id(anidb_id=a) or {}
        if int(d.get("year") or 0) != day.year or str(d.get("type") or "").upper() not in ("OVA", "MOVIE", "SPECIAL", "ONA"):
            continue
        s = clients.shoko_by_anidb(a, cache=cache)
        if not s and added < 3:
            added += 1
            try:
                sid, name = clients.shoko_ensure_anidb_series(a, cache=cache)
                s = {"series_id": sid, "name": name, "anidb_id": a}
            except Exception as ex:
                print(f"[WARN] AniDB #{a} could not be added: {str(ex)[:100]}")
        for e in clients.shoko_list_episodes(s["series_id"], ep_type="Episode", cache=cache) if s else []:
            dt = parser.parse_date(e.get("air_date"))
            if dt and abs((dt - day).days) <= 1 and not e.get("has_file") and abs(float(e.get("duration_min") or 0) - dur) <= max(4, 0.15 * dur):
                hits.append((s, e))
    return hits[0] if len(hits) == 1 else None


_FILLER = {"the", "a", "an", "of", "and", "no", "to", "in", "ova", "oad", "special", "specials", "movie", "film", "episode", "ep", "part", "vol", "volume", "gekijouban", "animation", "hen"}
_VERSION = {"version", "cut", "uncut", "extended", "edition", "remix", "director", "directors", "digest", "recap", "summary", "compilation", "commentary", "making", "offline", "live", "memory"}
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
_WHOLE_WORK = re.compile(r"(?:complete movie|movie|ova|oad|ona|web|special|tv special|tba|tbd|full movie|(?:episode|volume|vol|part|movie|ova|special) ?s?\d*|s?\d+)")


def _name_parts(text, drop=()):
    """(the words of a title that say which one it is, its numbers): 'Omnibus 04: Dawn Memories' -> ({omnibus, dawn, memories}, {4})"""
    words = [_ROMAN.get(w, w) for w in parser.norm_title(re.sub(r"(?<=\w)['’`](?=\w)", "", str(text or "").replace("²", " 2 "))).split()]
    return ({w for w in words if not w.isdigit() and w not in _FILLER and w not in drop},
            {str(int(w)) for w in words if w.isdigit() and int(w) < 1900})


def _same_name(a, b):
    """0..1: how much two titles, reduced by _name_parts, name the same thing. Different numbers never do."""
    (wa, na), (wb, nb) = a, b
    if not wa or not wb or (na and nb and not na & nb) or not any(len(w) >= 4 for w in wa & wb):
        return 0.0
    small, big = sorted((wa, wb), key=len)
    if (wa ^ wb) & _VERSION:
        return 0.0      # 'The Goodbye Kiss (Hadairo Shougeki Version)' is not 'The Goodbye Kiss'
    if small <= big and (len(small) >= 2 or len(big) <= 2) and len(small) >= 0.5 * len(big):
        return max(0.8, len(small) / len(big))
    return len(wa & wb) / len(wa | wb)


def _show_words(arr_hint):
    return set().union(*[_name_parts(t)[0] for t in [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or [])[:12]] or [set()])


def _only_share_the_show(a, b, arr_hint):
    """Two titles that both say something of their own and have nothing but the show's name in common. -> bool"""
    show = _show_words(arr_hint)
    wa, wb = _name_parts(a, show)[0], _name_parts(b, show)[0]
    both = parser.norm_title(a), parser.norm_title(b)
    return bool(len(wa) >= 2 and len(wb) >= 2 and not wa & wb and not any(_WHOLE_WORK.fullmatch(t) for t in both)
                and not any(x[:5] == y[:5] for x in wa for y in wb if len(x) >= 5 and len(y) >= 5))


def _own_entry_by_title(arr_hint, mi, cache=None):
    """A special whose whole title is an anime of its own: Sonarr's InuYasha S00E05 'InuYasha: Kuroi Tessaiga' is AniDB #7323,
    one episode of 29 minutes from 2008. The title has to be exact, the entry the only one, a single episode, of that year
    and length. Added to Shoko when it isn't there. -> (series, episode, why) or None"""
    aep = arr_hint["episodes"][0]
    title, dur, day = aep.get("title") or "", float((mi or {}).get("duration_min") or 0), parser.parse_date(aep.get("air_date"))
    if not dur or not day or len(parser.norm_title(title)) < 8 or parser.norm_title(title) == parser.norm_title(arr_hint.get("title") or ""):
        return None
    hits = {int(h["anidb_id"]): h for h in animedb.lookup_title(title) if h.get("anidb_id") and str(h.get("type") or "").upper() in ("SPECIAL", "OVA", "MOVIE", "ONA")
            and int(h.get("episodes") or 0) == 1 and abs(int(h.get("year") or 0) - day.year) <= 1 and abs(float(h.get("episode_minutes") or 0) - dur) <= max(3.0, 0.15 * dur)}
    if len(hits) != 1:
        return None
    aid = next(iter(hits))
    s = clients.shoko_by_anidb(aid, cache=cache)
    if not s:
        sid, name = clients.shoko_ensure_anidb_series(aid, cache=cache)
        s = {"series_id": sid, "name": name, "anidb_id": aid}
    eps = [e for e in clients.shoko_list_episodes(s["series_id"], ep_type="Episode", cache=cache)]
    if len(eps) != 1 or eps[0].get("has_file"):
        return None
    return s, eps[0], f"'{title}' is an anime of its own, AniDB #{aid}: same title, year and length ({dur:.0f} min)"


def match_by_name(arr_hint, series, filename, mi=None, cache=None, trust_name=False, rough=True):
    """What the model was asked for and a careful reader sees at once: a special or film whose title is that of one free
    AniDB episode ('Omnibus 03 Dawn Memories' -> Summer Pockets Movie 3) or of an entry of a single episode ('Hells
    Wind' -> Violence Jack: Hell's Wind), when the length says so too, or the day where AniDB has no length. Every other
    candidate must be clearly further off. -> (series, episode, why) or None"""
    eps = (arr_hint or {}).get("episodes") or []
    movie = (arr_hint or {}).get("media_type") == "movie"
    if not arr_hint or (not movie and len(eps) != 1):
        return None
    aep = eps[0] if eps else {}
    show = set() if movie else set().union(*[_name_parts(t)[0] for t in [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or [])[:12]] or [set()])
    if movie:
        want = [arr_hint.get("title"), re.sub(r"\s*\(\d{4}\).*$", "", filename or "")]
    else:
        want = [aep.get("title"), file_episode_title(filename)]
    want = [p for p in (_name_parts(t, show) for t in dict.fromkeys(t for t in want if t)) if p[0]]
    if not want:
        return None
    day, dur = parser.parse_date(aep.get("air_date")), float((mi or {}).get("duration_min") or 0)
    year = day.year if day else int(arr_hint.get("year") or 0) if movie else 0
    found = []
    for s in {int(x["series_id"]): x for x in series}.values():
        listed = clients.shoko_list_episodes(s["series_id"], cache=cache)
        normal = [e for e in listed if e["type"] == "Episode"]
        d = animedb.by_id(anidb_id=s["anidb_id"]) if s.get("anidb_id") else None
        usual = float((d or {}).get("episode_minutes") or 0)
        for e in listed:
            if e["type"] not in ("Episode", "Special", "Other") or (e["type"] == "Episode" and not movie and int(aep.get("season") or 0) and len(normal) > 6):
                continue
            t = parser.norm_title(e["title"])
            if _WHOLE_WORK.fullmatch(t):
                if e["type"] != "Episode" or len(normal) != 1:
                    continue
                names = [s.get("name")] + [(d or {}).get("title")] + list((d or {}).get("synonyms") or [])
            else:
                names = [e["title"]] + ([f"{s.get('name')} {e['title']}"] if movie else [])
            score = max([_same_name(w, _name_parts(n, show)) for w in want for n in names if n] or [0.0])
            if score < 0.5 and not (score >= 0.4 and not movie):
                continue
            if movie and e["type"] != "Episode" and not any(_name_parts(t)[0] <= w[0] for w in want):
                continue     # the 'Storyboards' of Castle in the Sky, 125 minutes too
            e_day, e_dur = parser.parse_date(e.get("air_date")), float(e.get("duration_min") or 0)
            if year and e_day and abs(e_day.year - year) > 2:
                continue
            if e_day and day and abs((e_day - day).days) > 120 and not _WHOLE_WORK.fullmatch(t):
                continue     # a namesake of another year half ('Battle Digest' of MF Ghost for Initial D's)
            long_ok = abs(e_dur - dur) <= max(2.0, 0.08 * dur) if dur and e_dur else abs(usual - dur) <= max(3.0, 0.12 * dur) if dur and usual and e["type"] == "Episode" else None
            day_ok = abs((e_day - day).days) <= 3 if day and e_day else None
            found.append((score, long_ok, day_ok, s, e))
    # a second candidate as good as the best: nobody can tell from the name alone
    found.sort(key=lambda x: (-x[0], x[1] is not True, x[2] is not True, abs(float(x[4].get("duration_min") or 0) - dur) if dur else 0))
    if not found:
        return None
    if 0.4 <= found[0][0] < 0.75 and found[0][1] and found[0][2] and len(found[0]) == 5:
        # 'Science Lesson 1 - Ether Space' and 'Science Course: Chapter 1 - Ether Space': half the words, but the same number, day and length,
        # and no other one with that number
        num = set().union(*[p[1] for p in want])
        same = [x for x in found if num and num & _name_parts(x[4]["title"], show)[1]]
        if len(same) == 1 and same[0] is found[0]:
            s, e = found[0][3], found[0][4]
            return None if e.get("has_file") else (s, e, f"'{e['title']}' of '{s.get('name')}': the same number, day ({aep.get('air_date')}) and length ({dur:.0f} min)")
    if found[0][0] < 0.75:
        return None
    score, long_ok, day_ok, s, e = found[0]
    listed = float(e.get("duration_min") or 0)
    if long_ok is False and rough and 0 < listed <= 30 and listed % 5 == 0 and dur >= 5 and abs(listed - dur) <= 0.25 * listed and not any(x[0] > score - 0.4 for x in found[1:]):
        long_ok = True      # AniDB's '25 minutes' is a guess ('The Yusuke Chapters' runs 21.6), and no other title comes near
    rivals = [x for x in found[1:] if x[0] > score - 0.2 and not (long_ok and x[1] is False) and not (day_ok and x[2] is False and x[1] is not True)]
    if rivals or e.get("has_file") or long_ok is False or not (long_ok or day_ok or trust_name):
        return None
    return s, e, f"'{e['title']}' of '{s.get('name')}' by name ({score:.0%})" + (f", length ({dur:.0f} min)" if long_ok else "") + (f", day ({aep.get('air_date')})" if day_ok else "")


def _entry_in_the_title(arr_hint, unadded, mi=None, cache=None):
    """A special TVDB lists under one show and AniDB as an episode of another: Genshiken S00E12 'More Otaku no Video 1985' is
    the second episode of 'Otaku no Video', an entry Shoko didn't have. The one entry whose whole name (three words or
    more) stands in the title is added, and its episode of that title taken (AniDB: '1985 More Otaku no Video'). -> (series, episode, why) or None"""
    aep = arr_hint["episodes"][0]
    want, show = parser.norm_title(aep.get("title") or ""), parser.norm_title(arr_hint.get("title") or "")
    named = {}
    try:
        known = [dict(x, title=x.get("title") or x.get("name")) for loc in (False, True) for x in clients.shoko_search_series(aep.get("title") or "", local_only=loc, cache=cache)[:10]] if len(want.split()) >= 3 else []
    except Exception:
        known = []
    for g in list(unadded or []) + known:
        t = parser.norm_title(g.get("title") or "")
        if g.get("anidb_id") and len(t.split()) >= 3 and len(t) >= 10 and f" {t} " in f" {want} " and t != want and t not in show and show not in t:
            named[int(g["anidb_id"])] = g
    if len(named) != 1:
        return None
    aid, g = next(iter(named.items()))
    sid, name = clients.shoko_ensure_anidb_series(aid, cache=cache)
    hits = [e for e in clients.shoko_list_episodes(sid, cache=cache) if sorted(parser.norm_title(e.get("title") or "").split()) == sorted(want.split()) and not e.get("has_file")]
    dur, listed = float((mi or {}).get("duration_min") or 0), float((hits[0].get("duration_min") if hits else 0) or 0)
    if len(hits) != 1 or (dur and listed and abs(dur - listed) > max(3.0, 0.15 * listed)):
        return None
    return {"series_id": sid, "name": name}, hits[0], f"'{hits[0]['title']}' is an episode of '{name}' (AniDB #{aid})"


_RE_SLOT_WARNING = re.compile(r"Release (?:says )?S\d+E\d+ (?:but Sonarr matched|vs Sonarr) S\d+E\d+")


def _film_in_a_series(arr_hint, mi, cache=None):
    """TMDB has each OVA of a series as a film of its own: 'Urusei Yatsura: Catch the Heart' (1989) is episode 9 of AniDB's Urusei
    Yatsura OVA series. The name after the colon is the episode's whole title, the name before it the series', in the same year and of
    a fitting length, in one place only. -> (series, episode, why) or None"""
    title = re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", arr_hint.get("title") or "")
    show, _, own = title.partition(":")
    want, year, dur = parser.norm_title(own), int(arr_hint.get("year") or 0), float((mi or {}).get("duration_min") or 0)
    head = parser.norm_title(show)
    if len(want.split()) < 2 or not head or not year or not dur:
        return None
    hits = []
    for x in clients.shoko_search_series(show.strip(), local_only=True, cache=cache)[:12]:
        if not parser.norm_title(x.get("name") or "").startswith(head):
            continue
        for e in clients.shoko_list_episodes(x["series_id"], cache=cache):
            day, ln = parser.parse_date(e.get("air_date")), float(e.get("duration_min") or 0)
            if parser.norm_title(e.get("title") or "") == want and day and day.year == year and ln and 0.75 <= dur / ln <= 1.3:
                hits.append((x, e))
    if len(hits) != 1 or hits[0][1].get("has_file"):
        return None
    x, e = hits[0]
    return x, e, f"the film '{title}' ({year}) is this episode of '{x['name']}': same title, year and length"


def try_deterministic_match(arr_hint, id_verified, filename, mapping_idx, global_unadded=None, mi=None, cache=None):
    """The exact lists, days and titles (_match_by_lists), and for specials and films a second look at the names. The name
    finds what no list has, and overrules a list that points at a differently named episode ('Ajin: Confront' listed as
    'Compel'; 'Two Shots' as 'Two Shots / All or Nothing')."""
    got, imported = _match_by_lists(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
    eps = (arr_hint or {}).get("episodes") or []
    movie = (arr_hint or {}).get("media_type") == "movie"
    if not arr_hint or got and (got.get("source") == "Override+Arr" or len(got.get("episode_ids") or []) > 1) or not (movie or len(eps) == 1):
        return got, imported
    warn = _blocking(arr_hint.get("arr_warning"))
    if warn and not movie and all(_SOFT.fullmatch(x) for x in warn.split("; ")):
        m, imp = _match_by_lists(dict(arr_hint, arr_warning=""), id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
        if m and int(m.get("confidence") or 0) >= 98 and len(m.get("episode_ids") or []) == 1 and not m.get("meta_flag") and _answers_the_warning(warn, m, arr_hint, id_verified, mi, cache):
            return dict(m, confidence=98, reason=m["reason"] + " (the release's own name and number say the same)"), imp
    if warn and not (_RE_SLOT_WARNING.search(warn) and not re.search(r"(?i)another (?:show|anime)|runtime", warn)):
        return got, imported    # the release itself is doubted: its slot's title proves nothing
    if not movie and int(eps[0].get("season") or 0) and got:
        return got, imported
    try:
        hit = match_by_name(arr_hint, id_verified, filename, mi, cache, rough=not got)
        if not hit and movie and not got and not warn:
            hit = _film_in_a_series(arr_hint, mi, cache)
        if not hit and not movie and not int(eps[0].get("season") or 0) and not warn:
            hit = _own_entry_by_title(arr_hint, mi, cache) or (_entry_in_the_title(arr_hint, global_unadded, mi, cache) if not got else None)
    except Exception as ex:
        print(f"[WARN] Match by name: {str(ex)[:120]}")
        hit = None
    if not hit or (got and hit[1]["episode_id"] in (got.get("episode_ids") or [])):
        return got, imported
    s, e, why = hit
    if got and not movie and not got.get("meta_flag"):
        # the list's episode is of the very day: it stays when it has no name of its own to compare ('OVA', High School DxD), or when the
        # better sounding one is of another day ('Nosa Kouko in a Pinch!' for the second, 'Also in a Pinch!?')
        day = parser.parse_date(eps[0].get("air_date"))
        mine = next((x for x in clients.shoko_list_episodes(got["series_id"], cache=cache) if x["episode_id"] == got["episode_ids"][0]), {})
        of_day = lambda x: bool(day and parser.parse_date(x.get("air_date")) and abs((parser.parse_date(x["air_date"]) - day).days) <= 1)
        show = _show_words(arr_hint)
        like = _same_name(_name_parts(eps[0].get("title"), show), _name_parts(mine.get("title"), show))
        if of_day(mine) and (_WHOLE_WORK.fullmatch(parser.norm_title(mine.get("title") or "")) or (like >= 0.4 and not of_day(e))):
            return got, imported
    if warn:
        show = set().union(*[_name_parts(t)[0] for t in [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or [])[:12]] or [set()])
        said = _name_parts(re.sub(r"[._]", " ", f"{arr_hint.get('torrent_name') or ''} {os.path.basename(str(arr_hint.get('original_file_path') or ''))}"))[0]
        mine = _name_parts(e["title"], show)[0]
        if not mine or not mine <= said:
            return got, imported    # the download never carried that title
    if got:
        why += f"; {got.get('source')} says '{got.get('episode_label')}', which has another name"
    return {"series_id": s["series_id"], "series_name": s.get("name"), "episode_ids": [e["episode_id"]], "anidb_id": None, "range_start": None, "range_end": None,
            "episode_label": f"{e['type']} {e['number']} - {e['title']}".strip(" -"), "confidence": 98, "source": "Name+Arr", "meta_flag": "", "reason": why}, imported


def _blocking(warn):
    """The part of a warning that doubts which episode the file is. One audio track where the name says two is no such doubt."""
    return "; ".join(x for x in (warn or "").split("; ") if x and not x.startswith("Dual-Audio regression"))


_SOFT = re.compile(r"Release (?:says )?S\d+E\d+ (?:but Sonarr matched|vs Sonarr) S\d+E\d+.*|Release ep #\d+ disagrees with Sonarr .*|Duration is only [\d.]+m for regular .*")


def _answers_the_warning(warn, m, arr_hint, id_verified, mi, cache):
    """The lists' own answer explains what the warning wonders about: 'Jormungand Perfect Order - 07' in Sonarr's S01E19 is episode 7
    of AniDB's 'Jormungand: Perfect Order', by number and by name; 3.5 minutes are what AniDB lists for Encouragement of Climb. -> bool"""
    e = next((x for x in clients.shoko_list_episodes(m["series_id"], cache=cache) if x["episode_id"] == m["episode_ids"][0]), None)
    if not e:
        return False
    dur, listed = float((mi or {}).get("duration_min") or 0), float(e.get("duration_min") or 0)
    if "Duration is only" in warn and not (dur and 0 < listed <= 7 and abs(dur - listed) <= 1.2):
        return False
    if not re.search(r"Release (?:says |ep |S\d)", warn):
        return True
    rel = os.path.basename(str(arr_hint.get("original_file_path") or arr_hint.get("scene_name") or arr_hint.get("torrent_name") or "").replace("\\", "/"))
    p = parser.parse_anime_filename(rel)
    if p.get("episode") is None or e.get("type") != "Episode" or int(e.get("number") or 0) != int(p["episode"]) or (dur and listed and abs(dur - listed) > max(4.0, 0.2 * listed)):
        return False
    aid = next((s.get("anidb_id") for s in id_verified if s.get("series_id") == m["series_id"]), None)
    d = animedb.by_id(anidb_id=aid) if aid else None
    toks = lambda t: {w for w in parser.norm_title(re.sub(r"[._]", " ", str(t or ""))).split() if len(w) >= 3 and not w.isdigit() and w not in _FILLER}
    show, said = set().union(*[toks(t) for t in [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or [])]), toks(rel)
    own = [toks(t) - show for t in [m.get("series_name"), (d or {}).get("title")] + list((d or {}).get("synonyms") or [])]
    return any(o and o <= said for o in own)


def _several_in_one(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi, cache):
    """One file in several Sonarr slots ('S00E24-E26', Stargazer's three stages): each slot is looked up by itself, and all of
    them have to be sure, of one series, and together as long as the file. -> match or None"""
    eps, got = arr_hint.get("episodes") or [], []
    for aep in eps:
        m, _ = _match_by_lists(dict(arr_hint, episodes=[aep], same_day=None), id_verified, filename, mapping_idx, global_unadded, mi=None, cache=cache)
        if not m or int(m.get("confidence") or 0) < 98 or len(m.get("episode_ids") or []) != 1 or m.get("meta_flag"):
            return None
        got.append(m)
    ids = list(dict.fromkeys(m["episode_ids"][0] for m in got))
    if len({m["series_id"] for m in got}) != 1 or len(ids) not in (1, len(eps)):
        return None
    listed = {e["episode_id"]: e for e in clients.shoko_list_episodes(got[0]["series_id"], cache=cache)}
    if any((listed.get(i) or {}).get("has_file") for i in ids):
        return None
    mins, dur = [float((listed.get(i) or {}).get("duration_min") or 0) for i in ids], float((mi or {}).get("duration_min") or 0)
    if not dur or not all(mins) or abs(sum(mins) - dur) > max(3.0, 0.15 * dur):
        return None
    return dict(got[0], episode_ids=ids, episode_label=" + ".join(dict.fromkeys(m["episode_label"] for m in got)), confidence=98, source="Several+Arr",
                reason=f"{len(eps)} Sonarr episodes in one file, together as long as it ({dur:.0f} min): " + "; ".join(m["reason"][:80] for m in got))


_RE_FILM_NUMBER = re.compile(r"(?i)\b(?:part|movie|film|chapter|act|vol(?:ume)?|episode)\.?\s*(\d{1,2}|[ivx]{1,4})\b|\s(\d{1,2}|[IVX]{1,4})\s*(?::|$)")


def _numbered_film(arr_hint, eps, mi):
    """'Girls und Panzer das Finale: Part 2' is 'Movie 2' of an entry with six: the number in the film's name, of that year and
    length. -> episode or None"""
    title = re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", arr_hint.get("title") or "")
    m = _RE_FILM_NUMBER.search(title)
    if not m:
        return None
    n = (m.group(1) or m.group(2)).lower()
    n = int(n) if n.isdigit() else int(_ROMAN.get(n) or 0)
    e = next((x for x in eps if x.get("number") == n), None)
    day, dur, want = parser.parse_date((e or {}).get("air_date")), float((mi or {}).get("duration_min") or 0), float((e or {}).get("duration_min") or 0)
    if not e or e.get("has_file") or not day or abs(day.year - int(arr_hint.get("year") or 0)) > 0 or (dur and want and abs(dur - want) > max(3.0, 0.1 * want)):
        return None
    return e if _WHOLE_WORK.fullmatch(parser.norm_title(e.get("title") or "")) or parser.titles_agree(parser.norm_title(title), e.get("title") or "") else None


def _match_by_lists(arr_hint, id_verified, filename, mapping_idx, global_unadded=None, mi=None, cache=None):
    if not arr_hint or _blocking(arr_hint.get("arr_warning")):
        return None, False
    today = datetime.date.today()

    # --- TIER 0: Exact Episode-Level AniBridge / User Override Coordinate Match! ---
    arr_eps = arr_hint.get("episodes") or []
    mtype = arr_hint.get("media_type", "show")
    ab_coords = []
    if mtype == "movie":
        ab_coords = mapping_idx.resolve_episode(tmdb_id=arr_hint.get("tmdb_id"), imdb_id=arr_hint.get("imdb_id"), media_type="movie")
    elif len(arr_eps) == 1:
        aep = arr_eps[0]
        ab_coords = mapping_idx.resolve_episode(
            tvdb_id=arr_hint.get("tvdb_id"), tmdb_id=arr_hint.get("tmdb_id"), imdb_id=arr_hint.get("imdb_id"),
            season=aep.get("season"), episode=aep.get("episode"), media_type="show",
        )

    if len(ab_coords) == 1:
        aid, etype, ep_nums, src_lbl = ab_coords[0]
        did_imp = False
        s_obj = clients.shoko_by_anidb(aid, cache=cache)
        if not s_obj:
            try:
                config.set_state(progress=f"Auto-importing AniBridge AniDB #{aid}...")
                nsid, nname = clients.shoko_ensure_anidb_series(aid, cache=cache)
                s_obj = {"series_id": nsid, "name": nname, "anidb_id": aid}
                did_imp = True
            except Exception as ex:
                print(f"[WARN] AniBridge auto-import failed for AniDB #{aid}: {ex}")
        if s_obj:
            all_s_eps = clients.shoko_list_episodes(s_obj["series_id"], ep_type=etype, cache=cache)
            matched_shoko = [e for e in all_s_eps if e["number"] in ep_nums and not e["has_file"]]
            if len(matched_shoko) == len(ep_nums) and matched_shoko and mtype != "movie" and len(arr_eps) == 1:
                # AniBridge's coordinate can be wrong (MHA S00E01 -> 'Hero Notebook' when it is the OVA 'Rescue!
                # Rescue Training!'): when Sonarr's episode title AND air date both disagree with it, it is not trusted
                # and the date/title tiers below (or the AI) decide
                a_t, d_bad_title = aep.get("title") or "", False
                a_dt = parser.parse_date(aep.get("air_date"))
                e_dt = parser.parse_date(matched_shoko[0].get("air_date"))
                t_bad = bool(parser.norm_title(a_t) not in ("", "tba", "tbd") and len(matched_shoko) == 1
                             and not parser.titles_agree(parser.norm_title(a_t), matched_shoko[0].get("title") or ""))
                if etype == "Episode" and len(matched_shoko) == 1 and len(parser.norm_title(a_t).split()) >= 2 and parser.norm_title(a_t) != parser.norm_title(matched_shoko[0].get("title") or ""):
                    # the episode of exactly that title is another one of the same series: AniBridge counts Gokujo.'s episodes 5 and 6 the
                    # other way round than TVDB
                    exact = [e for e in all_s_eps if parser.norm_title(e.get("title") or "") == parser.norm_title(a_t)]
                    if not exact and t_bad and a_dt and e_dt and a_dt != e_dt:     # "The Wet Bitches' Showdown!!" and 'Wet Bitch Showdown!!', of the same day
                        exact = [e for e in all_s_eps if parser.parse_date(e.get("air_date")) == a_dt and _same_name(_name_parts(a_t), _name_parts(e.get("title"))) >= 0.3]
                    if len(exact) == 1 and exact[0]["episode_id"] != matched_shoko[0]["episode_id"] and not exact[0]["has_file"]:
                        t_bad = d_bad_title = True
                if not t_bad and etype == "Special" and len(matched_shoko) == 1 and _only_share_the_show(a_t, matched_shoko[0].get("title"), arr_hint):
                    t_bad = True    # 'InuYasha: Kuroi Tessaiga' and 'InuYasha and Detective Conan Secret Conversation'
                # no date to compare: a special under another title is no proof ('Shunmuki: First Half' as the film's
                # special 2 'Cast Event': the list ties every special of the show to the film's by number)
                d_bad = d_bad_title or (bool(a_dt and abs((a_dt - e_dt).days) > 14) if e_dt else etype == "Special")
                if not t_bad and e_dt and a_dt and abs((a_dt - e_dt).days) > 300 and etype == "Episode" and _WHOLE_WORK.fullmatch(parser.norm_title(matched_shoko[0].get("title") or "")) \
                        and _check_runtime_flag(mi, matched_shoko[0].get("duration_min")):
                    t_bad = d_bad = True     # another year and another length, and only 'Part 2' for a title
                if t_bad and d_bad:
                    print(f"[MATCH] {src_lbl} coordinate AniDB #{aid} {etype} {ep_nums} ignored: Sonarr's '{a_t}' ({a_dt}) "
                          f"disagrees with '{matched_shoko[0].get('title')}' ({e_dt}) on title and date")
                    matched_shoko = []
            if mtype == "movie" and etype == "Episode" and _segments_of_film(all_s_eps, mi):
                return _film_in_stories(s_obj, all_s_eps, arr_hint), did_imp
            whole = _whole_of_parts(all_s_eps, matched_shoko, mi)
            if whole:
                return {
                    "series_id": s_obj["series_id"], "series_name": s_obj["name"], "episode_ids": [whole["episode_id"]],
                    "anidb_id": None, "range_start": None, "range_end": None, "episode_label": f"{whole['type']} {whole['number']} - {whole['title']}",
                    "confidence": 90 if whole["has_file"] else 99, "source": src_lbl, "meta_flag": "",
                    "reason": f"All parts in one file: AniDB #{aid} '{whole['title']}' ({src_lbl} names '{matched_shoko[0]['title']}')"
                              + (". You already have a copy of it: compare the two" if whole["has_file"] else ""),
                }, did_imp
            if len(matched_shoko) == len(ep_nums) and matched_shoko:
                e0 = matched_shoko[0]
                rt_warn = _check_runtime_flag(mi, e0.get("duration_min"))
                if rt_warn and etype == "Episode" and _double_finale(all_s_eps, e0, arr_eps, mi):
                    rt_warn = ""
                want_m, has_m = float(e0.get("duration_min") or 0), float((mi or {}).get("duration_min") or 0)
                if not rt_warn and mtype != "movie" and arr_eps and not arr_eps[0].get("season"):
                    rt_warn = _short_and_off(mi, want_m)
                if not rt_warn and etype != "Episode" and want_m >= 10 and has_m and not 0.65 <= has_m / want_m <= 1.45:
                    rt_warn = f"Runtime {has_m:.0f}m for a special of {want_m:.0f}m"   # 24 minutes as the 15-minute 'Sword Art Offline'
                flag = "wrong_metadata" if rt_warn else ""
                ep_dt = parser.parse_date(e0.get("air_date"))
                target_dt = parser.parse_date(arr_eps[0].get("air_date")) if arr_eps else None
                if not flag and ((ep_dt and (ep_dt - today).days > 1) or (target_dt and (target_dt - today).days > 1)):
                    flag = "early_release"
                lbl = " + ".join(f"{e['type']} {e['number']} - {e['title']}".strip(" -") for e in matched_shoko)
                rsn = f"Exact {src_lbl} coordinate -> AniDB #{aid} {etype} {ep_nums}" + (f" [WARN: {rt_warn}]" if rt_warn else "")
                return {
                    "series_id": s_obj["series_id"], "series_name": s_obj["name"],
                    "episode_ids": [e["episode_id"] for e in matched_shoko],
                    "anidb_id": None, "range_start": None, "range_end": None,
                    "episode_label": lbl, "confidence": 80 if rt_warn else 99,
                    "source": src_lbl, "meta_flag": flag, "reason": rsn,
                }, did_imp

    # --- TIER 1: Movie 1-ep match ---
    if mtype == "movie" and len(id_verified) == 1:
        s = id_verified[0]
        all_normal = clients.shoko_list_episodes(s["series_id"], ep_type="Episode", cache=cache)
        if len(all_normal) == 1 and all_normal[0]["number"] == 1 and not all_normal[0]["has_file"]:
            e = all_normal[0]
            rt_warn = _check_runtime_flag(mi, e.get("duration_min"))
            return {
                "series_id": s["series_id"], "series_name": s["name"],
                "episode_ids": [e["episode_id"]], "anidb_id": None, "range_start": None, "range_end": None,
                "episode_label": f"{e['type']} {e['number']} - {e['title']}".strip(" -"),
                "confidence": 80 if rt_warn else 99, "source": "IDs+Arr",
                "meta_flag": "wrong_metadata" if rt_warn else "",
                "reason": f"Exact 1-ep movie match via {arr_hint.get('arr')} (TMDB #{arr_hint.get('tmdb_id')})" + (f" [WARN: {rt_warn}]" if rt_warn else ""),
            }, False
        if _segments_of_film(all_normal, mi):
            return _film_in_stories(s, all_normal, arr_hint), False
        e = _numbered_film(arr_hint, all_normal, mi)
        if e:
            return {"series_id": s["series_id"], "series_name": s["name"], "episode_ids": [e["episode_id"]], "anidb_id": None, "range_start": None, "range_end": None,
                    "episode_label": f"{e['type']} {e['number']} - {e['title']}".strip(" -"), "confidence": 98, "source": "IDs+Arr", "meta_flag": "",
                    "reason": f"Film number {e['number']} of '{s['name']}', of the same year ({arr_hint.get('year')})"}, False
        return None, False

    if len(arr_eps) != 1:
        return (_several_in_one(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi, cache) if 2 <= len(arr_eps) <= 3 else None), False
    aep = arr_eps[0]
    is_s00 = (aep.get("season") == 0)
    want_type = None if is_s00 else "Episode"
    target_dt = parser.parse_date(aep.get("air_date"))
    target_title = parser.norm_title(aep.get("title") or parser.extract_filename_ep_title(filename))

    def title_matches_ep(s_name, ep_title, ep_num=None):
        if is_s00:
            if parser.norm_title(ep_title) in ("complete movie", "movie", "episode 1", "ova", "special", "web"):
                return parser.titles_agree(target_title, s_name)
            return parser.titles_agree(target_title, ep_title) or parser.titles_agree(target_title, s_name)
        return parser.titles_agree(target_title, ep_title) or (ep_num is not None and ep_num in (aep.get("episode"), aep.get("absolute")))

    allowed_types = ("Episode", "Special", "Other") if is_s00 else ("Episode",)
    all_eps = []
    for s in id_verified[:20]:
        for e in clients.shoko_list_episodes(s["series_id"], ep_type=want_type, cache=cache):
            if not e["has_file"] and e["type"] in allowed_types:
                all_eps.append((s, e))

    def ep_num_safe(e):
        # Date-only matches against generic/TBA titles picked "Episode N+1" when AniDB's
        # upcoming-episode dates were off (user undos: Secret Saint E12->13, Seven Knights E11->12).
        # Without a real title match, the episode number must agree too, in every season.
        if is_s00 or parser.titles_genuinely_match(target_title, e["title"]):
            return True
        if e.get("type") == "Episode" and e.get("number") is not None:
            return e["number"] in (aep.get("episode"), aep.get("absolute"), aep.get("scene_episode"), aep.get("scene_absolute"))
        return True

    def mk(s, e, conf, src, rsn, flag=""):
        rt_warn = _check_runtime_flag(mi, e.get("duration_min")) or (_short_and_off(mi, e.get("duration_min")) if is_s00 else "")
        if rt_warn:
            flag, conf, rsn = "wrong_metadata", min(conf, 80), f"{rsn} [WARN: {rt_warn}]"
        ep_dt = parser.parse_date(e.get("air_date"))
        if not flag and ((ep_dt and (ep_dt - today).days > 1) or (target_dt and (target_dt - today).days > 1) or (ep_dt and target_dt and (ep_dt - target_dt).days > 7)):
            flag = "early_release"
            rsn += f" [Early release: AniDB {e.get('air_date')} vs Arr {aep.get('air_date')}]"
        return {
            "series_id": s["series_id"], "series_name": s["name"],
            "episode_ids": [e["episode_id"]], "anidb_id": None, "range_start": None, "range_end": None,
            "episode_label": f"{e['type']} {e['number']} - {e['title']}".strip(" -"),
            "confidence": conf, "source": src, "meta_flag": flag, "reason": rsn,
        }

    if target_dt:
        exact = [(s, e) for s, e in all_eps if parser.parse_date(e["air_date"]) == target_dt and title_matches_ep(s["name"], e["title"], e["number"]) and ep_num_safe(e)]
        if len(exact) == 1:
            return mk(*exact[0], 99, "IDs+Arr", f"Exact AirDate {aep.get('air_date')} + Title match via {arr_hint.get('arr')} (S{aep.get('season')}E{aep.get('episode')})"), False

    if len(target_title) >= 6:
        thits = [(s, e) for s, e in all_eps if parser.norm_title(e["title"]) == target_title]
        if len(thits) == 1:
            return mk(*thits[0], 98, "Arr Title", f"Unique episode title match '{aep.get('title')}' via {arr_hint.get('arr')}"), False

    if target_dt:
        near = [(s, e) for s, e in all_eps if parser.parse_date(e["air_date"]) and abs((parser.parse_date(e["air_date"]) - target_dt).days) <= 1 and title_matches_ep(s["name"], e["title"], e["number"]) and ep_num_safe(e)]
        if len(near) == 1:
            return mk(*near[0], 98, "IDs+Arr ±1d", f"AirDate ±1d + Title match ({aep.get('air_date')} vs {near[0][1]['air_date']}) via {arr_hint.get('arr')} (S{aep.get('season')}E{aep.get('episode')})"), False

    if is_s00 and target_dt:
        # AniDB often leaves a special unnamed ('Episode S1' of Initial D: Legend is TVDB's 'Battle Digest', both
        # 2022-01-07, 47 of 50 minutes): the same day, the same length and the only one of its kind
        dur = float((mi or {}).get("duration_min") or 0)
        unnamed = [(s, e) for s, e in all_eps if e["type"] == "Special" and re.fullmatch(r"(?:episode )?s?\d+", parser.norm_title(e["title"]))
                   and parser.parse_date(e["air_date"]) == target_dt and dur and abs(dur - float(e.get("duration_min") or 0)) <= max(3, 0.1 * dur)]
        if len(unnamed) == 1:
            return mk(*unnamed[0], 98, "Date + length", f"AniDB's unnamed special of the same day ({aep.get('air_date')}) and length ({dur:.0f} min) as '{aep.get('title')}'"), False

    if is_s00 and target_dt and arr_hint.get("same_day") == 0:
        # one translator's 'Peach-colored Fantasy' is another's 'Pink Dream Story': the only thing AniDB has of that very day among
        # the show's entries, the only special TVDB has of it, and as long as the file
        dur = float((mi or {}).get("duration_min") or 0)
        that_day = [(s, e) for s, e in all_eps if parser.parse_date(e["air_date"]) == target_dt]
        if len(that_day) == 1 and dur >= 3 and abs(dur - float(that_day[0][1].get("duration_min") or 0)) <= max(1.5, 0.12 * dur):
            return mk(*that_day[0], 98, "Date + length", f"The only one of that day ({aep.get('air_date')}) on both sides, and of the same length ({dur:.0f} min), as '{aep.get('title')}'"), False

    if is_s00 and target_dt:
        hit = _special_of_own_entry(arr_hint, target_dt, mi, cache)
        if hit:
            return mk(*hit, 99, "Auto-Import+Arr", f"'{hit[0]['name']}' is an anime of its own on AniDB: the same day ({aep.get('air_date')}) and length as '{aep.get('title')}'"), True

    if not is_s00 and target_dt and aep.get("episode") is not None:
        early_hits = [
            (s, e) for s, e in all_eps
            if e.get("number") in (aep.get("episode"), aep.get("absolute"))
            and parser.parse_date(e["air_date"]) and abs((parser.parse_date(e["air_date"]) - target_dt).days) <= 8
            and title_matches_ep(s["name"], e["title"], e["number"])
        ]
        if len(early_hits) == 1:
            return mk(*early_hits[0], 98, "IDs+Arr", f"Ep #{early_hits[0][1]['number']} + Streaming/TV ±8d AirDate match ({aep.get('air_date')} vs {early_hits[0][1]['air_date']}) via {arr_hint.get('arr')}", flag="early_release"), False

    if global_unadded and (target_dt or len(target_title) >= 6):
        ghits = []
        for g in global_unadded[:15]:
            aid = g.get("anidb_id")
            if not aid or parser.title_year_conflicts(g.get("title"), target_dt):
                continue
            ceps = clients.shoko_list_anidb_episodes(aid, ep_type=want_type, cache=cache)
            matched_ce = False
            for ge in ceps:
                gdt = parser.parse_date(ge["air_date"])
                dt_ok = bool(target_dt and gdt and abs((gdt - target_dt).days) <= 1 and title_matches_ep(g.get("title") or "", ge["title"], ge["number"]))
                title_ok = bool(len(target_title) >= 6 and parser.norm_title(ge["title"]) == target_title)
                if dt_ok or title_ok:
                    ghits.append((aid, g.get("title") or f"AniDB #{aid}", ge["number"], ge["title"], ge["air_date"]))
                    matched_ce = True
            if not matched_ce and not ceps and g.get("episodes") == 1 and target_dt:
                sdt = parser.parse_date(g.get("start_date"))
                if sdt and abs((sdt - target_dt).days) <= 1 and parser.titles_agree(target_title, g.get("title")):
                    ghits.append((aid, g.get("title") or f"AniDB #{aid}", 1, g.get("title") or "Ep 1", g.get("start_date")))
        if len(ghits) == 1:
            aid, gtitle, ep_num, _, _ = ghits[0]
            try:
                config.set_state(progress=f"Auto-importing matched AniDB #{aid} ({gtitle})...")
                new_sid, new_name = clients.shoko_ensure_anidb_series(aid, cache=cache)
                all_new = clients.shoko_list_episodes(new_sid, cache=cache)
                cand_e = [e for e in all_new if not e["has_file"] and e["type"] == "Episode" and e["number"] == ep_num]
                if not cand_e and len([e for e in all_new if e["type"] == "Episode"]) == 1:
                    cand_e = [e for e in all_new if e["type"] == "Episode" and not e["has_file"]]
                if cand_e:
                    e = cand_e[0]
                    return mk({"series_id": new_sid, "name": new_name}, e, 99, "Auto-Import+Arr", f"Auto-imported AniDB #{aid} ({new_name}) & matched '{e['title']}' ({e['air_date']}) via {arr_hint.get('arr')}"), True
            except Exception as ex:
                print(f"[WARN] Deterministic auto-import failed for AniDB #{aid}: {ex}")
    return None, False


SUBMIT_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_proposal",
        "description": "Submit your final verified match proposal for human approval. Mode A (local Shoko series): series_id + episode_ids. Mode B (not local yet): try import_anidb_series(anidb_id) first.",
        "parameters": {
            "type": "object",
            "properties": {
                "matched": {"type": "boolean"},
                "series_id": {"type": ["integer", "null"]},
                "episode_ids": {"type": "array", "items": {"type": "integer"}},
                "episode_numbers": {"type": "array", "items": {"type": "integer"}, "description": "Optional fallback: episode number(s) like [1] if unsure of Shoko episode_id."},
                "episode_type": {"type": "string", "enum": ["Episode", "Special", "Other"]},
                "anidb_id": {"type": ["integer", "null"]},
                "range_start": {"type": ["string", "null"]},
                "range_end": {"type": ["string", "null"]},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
                "metadata_flag": {"type": "string", "enum": ["ok", "early_release", "wrong_metadata"]},
                "reason": {"type": "string"},
            },
            "required": ["matched", "confidence", "metadata_flag", "reason"],
        },
    },
}

TOOLS = [
    {"type": "function", "function": {"name": "search_anilist_mal", "description": "Search AniList online (resolves titles, dates, and AniDB IDs).", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "lookup_anime_db", "description": "Offline anime database (AniDB/MAL/AniList/Kitsu ids, type TV/MOVIE/OVA/SPECIAL, episode count, episode length, year) by exact title or synonym. Fast and reliable: try before web_search.", "parameters": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}}},
    {"type": "function", "function": {"name": "reference_episodes", "description": "Kitsu's episode list (number, title, air date, minutes) for an AniDB id: a second opinion on episode titles and numbering.", "parameters": {"type": "object", "properties": {"anidb_id": {"type": "integer"}, "ep_min": {"type": "integer"}, "ep_max": {"type": "integer"}}, "required": ["anidb_id"]}}},
    {"type": "function", "function": {"name": "web_search", "description": "Search via SearXNG for early streaming releases, alternate orderings, or AniDB/MAL IDs.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "search_shoko_series", "description": "Search local Shoko anime series.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "search_anidb_global", "description": "Search ALL AniDB series globally in Shoko.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "import_anidb_series", "description": "Import an unadded AniDB series (metadata only) into Shoko and return its local series_id + episodes.", "parameters": {"type": "object", "properties": {"anidb_id": {"type": "integer"}}, "required": ["anidb_id"]}}},
    {"type": "function", "function": {"name": "get_related_anidb", "description": "Get sequels, prequels, specials, and movies related to an AniDB ID.", "parameters": {"type": "object", "properties": {"anidb_id": {"type": "integer"}}, "required": ["anidb_id"]}}},
    {"type": "function", "function": {"name": "list_series_episodes", "description": "List episodes for a local Shoko series_id.", "parameters": {"type": "object", "properties": {"series_id": {"type": "integer"}, "search": {"type": "string"}, "ep_min": {"type": "integer"}, "ep_max": {"type": "integer"}, "ep_type": {"type": "string"}}, "required": ["series_id"]}}},
    SUBMIT_TOOL,
]


_RE_EP_TITLE = re.compile(r"\bS\d{1,3}E\d{1,4}(?:-?E\d{1,4})*\s+-\s+(?:\d{1,4}(?:-\d{1,4})?\s+-\s+)?(.+?)\s*(?:\[|$)", re.I)
_GENERIC_EP = re.compile(r"^(?:episode|ep|part|chapter|tba|tbd)?\s*\d*$", re.I)


def file_episode_title(filename):
    """The episode title Sonarr writes into the file name ('Show - S01E05 - 005 - Title [..]'), or ''."""
    base = os.path.splitext(os.path.basename((filename or "").replace("\\", "/")))[0]
    m = _RE_EP_TITLE.search(base)
    t = (m.group(1).strip(" -._") if m else "")
    return "" if not t or _GENERIC_EP.match(t) else t


def _title_tokens(t):
    return {w for w in parser.norm_title(t or "").split() if len(w) >= 3}


_PLACEHOLDER_EP = re.compile(r"^(?:complete movie|movie|ova|oad|special|tv special|web|part \d+|episode \w+|ep\.? ?\d+)$", re.I)


def ep_title_vs(file_t, sid, eid, valid_eps, valid_series):
    """How well the file's episode title matches an episode; AniDB's placeholder titles ('Complete Movie' for every
    film) say nothing, so the series name is compared instead. -> overlap or None"""
    _s, _l, _d, ep_t, _h = valid_eps[(sid, eid)]
    if _PLACEHOLDER_EP.match(parser.norm_title(ep_t or "")) or len(_title_tokens(ep_t or "")) < 2:
        # the title lives in the series name: a one-episode OVA's file says 'Harem Bomber', its AniDB entry is
        # 'Violence Jack: Harem Bomber-hen' while Shoko shows the English 'Violence Jack: Slumking'. Every name of
        # the series counts.
        names = [valid_series.get(sid) or _s]
        try:
            from . import animedb
            names += [h.get("title") or "" for h in animedb.lookup_title(names[0], limit=3)]
        except Exception:
            pass
        scores = [x for x in (title_overlap(file_t, n) for n in names if n) if x is not None]
        if scores:
            return max(scores)
        return title_overlap(file_t, ep_t)
    return title_overlap(file_t, ep_t)


def title_overlap(a, b):
    """Share of the shorter title's significant words found in the other; None when either has fewer than 2."""
    ta, tb = _title_tokens(a), _title_tokens(b)
    if len(ta) < 2 or len(tb) < 2:
        return None
    return len(ta & tb) / min(len(ta), len(tb))


def _find_titled_episode(ep_title, show_title, cache, record_series, record_eps, valid_eps):
    """Local Shoko series named like the show whose episode carries the file's episode title (long shows continue as
    separate AniDB series: Bleach -> Thousand-Year Blood War). Found episodes become valid answers. -> [(sid, eid)]"""
    if not show_title:
        return []
    try:
        series = clients.shoko_search_series(show_title, local_only=True, cache=cache)[:6]
    except Exception:
        return []
    record_series(series)
    hits = []
    for s in series:
        try:
            eps = clients.shoko_list_episodes(s["series_id"], cache=cache)
        except Exception:
            continue
        good = [e for e in eps if (title_overlap(ep_title, e.get("title")) or 0) >= 0.6]
        if good:
            record_eps(int(s["series_id"]), good)
            hits += [(int(s["series_id"]), e["episode_id"]) for e in good]
    return [h for h in hits if h in valid_eps][:2]


def _dup_verdict(file_id, rel_path, eid, cache=None):
    """Which copy to keep when the episode already has a file: audio first (your profile's order), then resolution
    and source, then size. Says where the other copy is, so the worse one can be deleted and its Sonarr slot
    unmonitored (Grisaia: the same OVAs sit in two Sonarr series, The Fruit of Grisaia S00E14-16 and Phantom Trigger
    S00E01-03). -> a sentence ending in a space, or ''"""
    try:
        from . import evidence
        ep = http_pool.shoko_req("GET", f"/api/v3/Episode/{int(eid)}?includeFiles=true", timeout=20) or {}
        others = [f for f in ep.get("Files") or [] if int(f.get("ID") or 0) != int(file_id)]
        if not others:
            return ""
        me = http_pool.shoko_req("GET", f"/api/v3/File/{int(file_id)}", timeout=20) or {}
        def key(path, size, fid=None):
            name = os.path.basename(str(path or "").replace("\\", "/"))
            au = None
            try:   # the real audio tracks beat a name that doesn't say ('[hchcsen] ... [BD Remux 1080p AVC FLAC]')
                au = evidence.audio_rank_tracks((clients.shoko_mediainfo(fid) or {}).get("audio_langs")) if fid else None
            except Exception:
                au = None
            return (evidence.audio_rank(name) if au is None else au, evidence.quality_rank(path), int(size or 0)), name
        mine, _ = key(rel_path, me.get("Size"), file_id)
        best = None
        for f in others:
            fo = http_pool.shoko_req("GET", f"/api/v3/File/{int(f['ID'])}", timeout=20) or {}
            path = ((fo.get("Locations") or [{}])[0]).get("RelativePath") or ""
            k, name = key(path, fo.get("Size"), f["ID"])
            if best is None or k > best[0]:
                best = (k, name, path, int(fo.get("Size") or 0))
        gb = lambda n: f"{n / 1e9:.1f} GB"
        where = os.path.dirname(best[2].replace("\\", "/")).strip("/") or "another folder"
        if mine > best[0]:
            return (f"Keep THIS copy ({gb(int(me.get('Size') or 0))}): it beats the existing one in '{where}' "
                    f"({best[1][:70]}, {gb(best[3])}); approve it, then delete the other copy and unmonitor its slot. ")
        return (f"The existing copy in '{where}' is better ({best[1][:70]}, {gb(best[3])}): delete this one "
                f"({gb(int(me.get('Size') or 0))}) and unmonitor its Sonarr slot. ")
    except Exception:
        return ""


def run_agent_match(file_id, rel_path, filename, arr_hint, initial_series, global_unadded, anilist_hits, mapping_idx, cache=None, trace_turns=None):
    valid_series, valid_eps, valid_anidb = {}, {}, {}
    today = datetime.date.today()
    imported_any = False

    def record_series(slist):
        for s in slist:
            if s.get("series_id"):
                valid_series[int(s["series_id"])] = s["name"]

    def record_global(glist):
        for g in glist:
            if g.get("anidb_id"):
                valid_anidb[int(g["anidb_id"])] = g.get("title") or f"AniDB #{g['anidb_id']}"

    def record_eps(sid, eps):
        sname = valid_series.get(sid, f"Series#{sid}")
        for e in eps:
            ep_len[(sid, e["episode_id"])] = e.get("duration_min")
            valid_eps[(sid, e["episode_id"])] = (sname, f"{e['type']} {e['number']} - {e['title']}".strip(" -"), e.get("air_date") or "", e.get("title") or "", bool(e.get("has_file")))

    ep_len = {}

    record_series(initial_series)
    record_global(global_unadded)
    mi = clients.shoko_mediainfo(file_id, cache=cache)
    parsed_fn = parser.parse_anime_filename(filename)

    arr_eps_chk = (arr_hint or {}).get("episodes") or []
    arr_dt_chk = parser.parse_date(arr_eps_chk[0].get("air_date")) if len(arr_eps_chk) == 1 else None
    arr_title_chk = (arr_eps_chk[0].get("title") or "") if arr_eps_chk else ""
    arr_warning = (arr_hint or {}).get("arr_warning") or ""
    arr_dt_guard = None if arr_warning else arr_dt_chk

    ep_hint, abs_hint = parsed_fn["episode"], parsed_fn["absolute"]
    arr_is_special = len(arr_eps_chk) == 1 and int(arr_eps_chk[0].get("season") or 0) == 0

    def _titled_special(sid_, eid_):
        """A Season 0 film/OVA whose title the file carries: theatrical and streaming dates are often months apart
        (Zombie Land Saga: Yumeginga Paradise, 2025-10-24 in Japan, 2026-01-19 on TVDB), so the date guard doesn't apply."""
        if not arr_is_special or (sid_, eid_) not in valid_eps:
            return False
        want = file_ep_title or arr_title_chk
        sname, _lbl, _dt, ep_t, _has = valid_eps[(sid_, eid_)]
        return max(title_overlap(want, sname) or 0, title_overlap(want, ep_t) or 0, title_overlap(want, valid_series.get(sid_) or "") or 0) >= 0.6
    file_ep_title = file_episode_title(filename)
    title_warned = set()
    date_warned = set()

    def _day_is_off(sid_, eid_):
        """TVDB's day for a special can be plain wrong (Aquarion's film 'The Wings of Glory' two months late, Gundam-san's shorts two years):
        an answer that fits the file's length closely and is given again after the warning is kept, for you to approve. -> bool"""
        d, ln = float(mi.get("duration_min") or 0), float(ep_len.get((sid_, eid_)) or 0)
        if arr_is_special and _length_fits(d, ln) and _likeness(file_ep_title or arr_title_chk, valid_eps[(sid_, eid_)][3]) >= 0.5:
            return True   # title and length agree: TVDB has Gundam-san's shorts on the day of the discs
        return bool(arr_is_special and (sid_, eid_) in date_warned and d and ln and abs(d - ln) <= max(0.6, 0.08 * ln))

    def _known_series(sid_):
        """The AI may name a series a tool told it about without listing its episodes ('episode 6 of series 3648', in its last turn):
        right, and thrown away as unverified. Its episodes are read then, so the number can be looked up."""
        if sid_ in valid_series and not any(k[0] == sid_ for k in valid_eps):
            record_eps(sid_, clients.shoko_list_episodes(sid_, cache=cache))
        return sid_ in valid_series

    def _with_episodes(found):
        """The episodes of the first local series a tool found, so no turn is spent asking for them. -> text"""
        for sid_ in found:
            if sid_ and int(sid_) in valid_series and not any(k[0] == int(sid_) for k in valid_eps):
                eps_ = clients.shoko_list_episodes(int(sid_), cache=cache)
                record_eps(int(sid_), eps_)
                return f"\nEPISODES OF LOCAL series_id={int(sid_)} ({valid_series[int(sid_)]}), total={len(eps_)}:\n" + "\n".join(_ep_line(e) for e in eps_[:20])
        return ""

    def _wrong_length(sid_, eids_):
        """Together, the episodes the AI chose can't be this file. -> warning or ''"""
        lens = [ep_len.get((sid_, x)) for x in eids_]
        if not lens or not all(lens):
            return ""
        return _check_runtime_flag(mi, sum(lens)) or (_short_and_off(mi, lens[0]) if len(lens) == 1 else "")
    length_warned = set()
    preloaded = []
    for s in initial_series:
        if len(preloaded) >= 3:
            break
        sid = s["series_id"]
        eps = clients.shoko_list_episodes(sid, cache=cache)
        if arr_dt_guard and eps:
            ep_dts = [parser.parse_date(e["air_date"]) for e in eps if parser.parse_date(e["air_date"])]
            if ep_dts and all(abs((d - arr_dt_guard).days) > 365 for d in ep_dts) and not any(d > today for d in ep_dts):
                continue
        if len(eps) > 15:
            pivots = [x for x in (ep_hint, abs_hint) if x is not None]
            if pivots:
                near = [e for e in eps if (e["number"] is not None and any(abs(e["number"] - pv) <= 5 for pv in pivots)) or e["type"] in ("Special", "Other")]
                eps_show = near[:15] if near else eps[:15]
            else:
                eps_show = eps[:15]
            if file_ep_title:   # the episode whose title the file carries, wherever it is in a long series
                titled = [e for e in eps if (title_overlap(file_ep_title, e.get("title")) or 0) >= 0.6 and e not in eps_show]
                eps_show = titled[:3] + eps_show
        else:
            eps_show = eps
        record_eps(sid, eps_show)
        lines = [_ep_line(e) for e in eps_show]
        preloaded.append(f"SERIES {sid} (AniDB {s.get('anidb_id')}): {s['name']} (total_eps={len(eps)})\n  " + "\n  ".join(lines))

    close_lines = []
    if arr_is_special or not arr_eps_chk or (arr_hint or {}).get("look_closely"):
        try:
            sids = [(int(s["series_id"]), s.get("anidb_id")) for s in initial_series[:4] if s.get("series_id")]
            for _sid, aid_ in sids[:2]:
                for r_ in clients.shoko_related_anidb(aid_, cache=cache):
                    if r_.get("shoko_id") and int(r_["shoko_id"]) not in [x[0] for x in sids] and len(sids) < 14:
                        sids.append((int(r_["shoko_id"]), r_.get("anidb_id")))
                        valid_series.setdefault(int(r_["shoko_id"]), r_.get("title") or "")
            lists = [(s_, clients.shoko_list_episodes(s_, cache=cache)) for s_, _a in sids]
            for s_, es_, why_ in _close_to_file(lists, file_ep_title or arr_title_chk, mi.get("duration_min")):
                record_eps(s_, es_)
                close_lines.append(f"series {s_} ({valid_series.get(s_) or ''}) fits by {why_}: " + " + ".join(_ep_line(e) for e in es_))
        except Exception as ex:
            print(f"[WARN] Close specials: {ex}")

    early_note = ""
    if not arr_dt_chk or arr_dt_chk > today or arr_title_chk.upper() in ("TBA", "TBD"):
        early_note = "\nNOTE: Sonarr/Arr says unreleased/future/TBA. Use web_search or search_anilist_mal to verify early streaming drops (AMZN/NF/CR) and set metadata_flag='early_release' or 'wrong_metadata'."

    sys_prompt = (
        "You are an expert anime librarian matching unrecognized files to Shoko/AniDB for human review.\n"
        f"TODAY IS {today.isoformat()}.{early_note}\n"
        "STRICT RULES:\n"
        "- For S00: Sonarr S00E04 / S00E52 is TVDB's Specials counter; map to Episode 1 / Other 1 of the matching AniDB special/movie series.\n"
        "- NEVER match a 2023-2026 file to a 1970s-2021 series just because episode numbers match.\n"
        "- LENGTH: each episode line gives AniDB's length. Compare it with MEDIAINFO duration_min: the right episode is normally within a minute or two. Between two similar titles the one with the file's length is right.\n"
        "- DATES OF SPECIALS: Sonarr's day for a special is often a disc's or a streaming day, months or years after AniDB's. Never turn down a special for its day when title and length fit.\n"
        "- SEVERAL IN ONE FILE: short episodes that are one story in parts ('(1)' to '(4)', '1-1' to '1-4', a numbered run named 'A...F') may sit together in one file. When one alone is too short and together they are as long as the file, submit ALL their ids in episode_ids.\n"
        "- NOT ONLY EPISODES: specials (S), trailers and promos (T) and others (O) are entries too. When the file is one of them, that is the match.\n"
        "- The lists above are cut short. Before you say an entry doesn't exist, call list_series_episodes with search=<a word of the title>.\n"
        "- AN ENTRY WITHOUT A REAL TITLE ('OVA', 'Episode S1', 'Special 1') is matched by its series, its length and its day.\n"
        "- Prefer EMPTY episodes over HAS_FILE (1 file per episode).\n"
        "- A SPECIAL MAY BELONG TO ANOTHER ANIME: TVDB lists some OVAs as specials of a related show. When the file is really an episode of another AniDB entry, that IS the match: import_anidb_series(anidb_id) if needed, then submit that entry's episode. Never answer 'no match' only because it isn't an episode of the show in the folder name.\n"
        "- ORDERING CHECK: Before claiming wrong_metadata on an episode number/date gap, use web_search to check Broadcast vs DVD vs Chronological vs Streaming orderings.\n"
        "- PRE-IMPORT / TORRENT CHECK: If arr_warning is set or original_file_path/torrent_name contradicts Sonarr/Radarr, match what the file ACTUALLY is and set metadata_flag='wrong_metadata'.\n"
        "- NEVER invent IDs; ONLY pass series_id, episode_ids (FIRST number before '|'), or anidb_id returned by tools or prompts."
    )
    sib_lines = []
    try:
        folder_dir = os.path.dirname(rel_path.replace("\\", "/")).lower()
        if folder_dir:
            for s in initial_series[:2]:
                sf = http_pool.shoko_req("GET", f"/api/v3/Series/{int(s['series_id'])}/File?include=XRefs&pageSize=30&page=1", timeout=10)
                for fobj in (sf.get("List", []) if isinstance(sf, dict) else []):
                    locs = fobj.get("Locations") or []
                    if not locs:
                        continue
                    lrp = (locs[0].get("RelativePath") or "").replace("\\", "/")
                    if os.path.dirname(lrp).lower() != folder_dir:
                        continue
                    ep0 = next((ep for sb in (fobj.get("SeriesIDs") or []) if (sb.get("SeriesID") or {}).get("ID") == s["series_id"] for ep in (sb.get("EpisodeIDs") or [])), None)
                    if ep0 and (int(s["series_id"]), int(ep0.get("ID") or 0)) in valid_eps:
                        elbl = valid_eps[(int(s["series_id"]), int(ep0["ID"]))][1]
                        sib_lines.append(f"{os.path.basename(lrp)[:80]} -> Series #{s['series_id']} ({s['name']}) | {elbl}")
                    if len(sib_lines) >= 6:
                        break
    except Exception:
        pass

    # Entries of the same show whose episode length fits this file (Summer Pockets 'Omnibus 01-04', 84-88 min each,
    # are the 4-part 'Summer Pockets Movie', AniDB 19596, not the 23-min TV episodes the names point at)
    length_fit = []
    try:
        fmin = float((mi or {}).get("duration_min") or 0)
        if fmin >= 15:
            names = [str(x.get("name") or "") for x in initial_series[:3] if isinstance(x, dict)]
            top = rel_path.replace("\\", "/").strip("/").split("/")[0]
            names.append(re.sub(r"\s*[\[(].*$", "", top))
            seen = set()
            for nm in names:
                for h in animedb.lookup_title(nm):
                    em, aid = h.get("episode_minutes"), h.get("anidb_id")
                    if aid and em and aid not in seen and abs(em - fmin) <= max(4, 0.15 * fmin):
                        seen.add(aid)
                        length_fit.append(h)
                        local = clients.shoko_by_anidb(aid, cache=cache)
                        if local:
                            valid_series[local["series_id"]] = local["name"]
                            h["shoko_series_id"] = local["series_id"]
                            # its episodes go first in the preload, so a title match is in plain sight
                            leps = clients.shoko_list_episodes(local["series_id"], cache=cache)[:30]
                            record_eps(local["series_id"], leps)
                            preloaded.insert(0, f"SERIES {local['series_id']} (AniDB {aid}): {local['name']} (total_eps={len(leps)}, {h.get('episode_minutes')} min each, LENGTH FITS THIS FILE)\n  "
                                             + "\n  ".join(_ep_line(e) for e in leps))
                        else:
                            valid_anidb[int(aid)] = h.get("title") or f"AniDB #{aid}"
    except Exception as ex:
        print(f"[WARN] length-fit lookup failed: {ex}")

    user_msg = (
        f"FILE_ID: {file_id}\nREL_PATH: {rel_path}\nFILENAME: {filename}\n"
        f"PARSED_FILENAME: {json.dumps(parsed_fn, ensure_ascii=False)}\n"
        + (f"EPISODE TITLE IN FILE NAME: {file_ep_title} (the right episode's title usually matches it; season/episode numbers may follow TVDB, not AniDB)\n" if file_ep_title else "")
        + f"MEDIAINFO: {json.dumps(mi, ensure_ascii=False)}\n"
        f"ARR/TAG HINT: {json.dumps(arr_hint, ensure_ascii=False) if arr_hint else 'None'}\n"
        + (f"LOOK CLOSELY: Sonarr's slot and the file don't agree: {'; '.join(arr_hint['look_closely'])}. Sonarr may have the file in the wrong slot, or number differently from AniDB. Work out which episode the FILE is, from the release's own name, the title, the length and the files beside it.\n" if (arr_hint or {}).get("look_closely") else "") +
        f"ANILIST PRELOAD: {json.dumps(anilist_hits[:5], ensure_ascii=False) if anilist_hits else 'None'}\n"
        f"GLOBAL_UNADDED_ANIDB: {json.dumps(global_unadded[:12], ensure_ascii=False)}\n"
        f"SIBLING FILES IN SAME FOLDER: {json.dumps(sib_lines, ensure_ascii=False) if sib_lines else 'None'}\n"
        + (f"SAME-SHOW ENTRIES WHOSE EPISODE LENGTH FITS THIS {round(float(mi.get('duration_min')))}-MIN FILE (anime-offline-database; a recap/omnibus/film cut is usually one of these, not a TV episode; import it with import_anidb_series if it isn't local): {json.dumps(length_fit, ensure_ascii=False)}\n" if length_fit else "")
        + ("CLOSEST ENTRIES of this show and its relatives (by title, length or both; check them first, none of them has to be right):\n  " + "\n  ".join(close_lines) + "\n" if close_lines else "")
        + llm_agent.lessons_for("match", f"{filename} {' '.join(str(x.get('name') or '') for x in initial_series[:3] if isinstance(x, dict))}") +
        f"LOCAL SERIES CANDIDATES: {json.dumps(initial_series[:12], ensure_ascii=False)}\n\n"
        f"PRELOADED LOCAL EPISODES:\n" + ("\n\n".join(preloaded) if preloaded else "None")
    )
    messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_msg}]

    proposal, imports_used, max_turns, force_nothink = None, 0, 6, False
    for turn in range(max_turns):
        clients.wait_for_vram_budget()
        config.set_state(stage="scan_ai", sub=f"{filename[:55]} (AI turn {turn+1}/{max_turns})", progress=f"AI Agent (turn {turn+1}/{max_turns}): {filename[:55]}")
        turn_tools = [SUBMIT_TOOL] if turn == max_turns - 1 else TOOLS
        if turn == max_turns - 1:
            messages.append({"role": "user", "content": "Final turn: call submit_proposal now with your verified local match (or matched=false)."})

        resp = http_pool.http_json(
            "POST", f"{config.OLLAMA_URL}/api/chat",
            payload={
                "model": config.OLLAMA_MODEL, "stream": False,
                "think": (False if force_nothink else (turn < max_turns - 1)),
                "keep_alive": "2m", "tools": turn_tools,
                "options": {"temperature": 0.1, "num_ctx": config.LLM_NUM_CTX, "num_predict": 2048},
                "messages": messages,
            },
            timeout=240,
        )
        msg = resp.get("message") or {}
        messages.append({k: v for k, v in msg.items() if k != "thinking"})

        tcalls = msg.get("tool_calls") or []
        t_rec = {
            "turn": turn + 1, "prompt_tokens": resp.get("prompt_eval_count"), "eval_tokens": resp.get("eval_count"),
            "done_reason": resp.get("done_reason"), "thinking_preview": (msg.get("thinking") or "")[:350],
            "content_preview": (msg.get("content") or "")[:250], "calls": [],
        }
        if trace_turns is not None:
            trace_turns.append(t_rec)

        if not tcalls:
            txt = (msg.get("content") or "").strip()
            m = re.search(r"\{.*\}", txt, re.S)
            if m:
                try:
                    proposal = json.loads(m.group(0))
                    break
                except Exception:
                    pass
            if turn < max_turns - 1:
                force_nothink = True
                messages.append({"role": "user", "content": "Do not output prose—call a tool or submit_proposal now."})
                continue
            break

        for tc in tcalls:
            fn = (tc.get("function") or {}).get("name")
            raw_args = (tc.get("function") or {}).get("arguments")
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})

            if fn == "submit_proposal":
                p_sid = args.get("series_id")
                p_eids = [int(x) for x in (args.get("episode_ids") or ([args["episode_id"]] if args.get("episode_id") else [])) if x is not None]
                if p_sid is not None:
                    _known_series(int(p_sid))
                if p_sid is not None and (not p_eids or any((int(p_sid), eid) not in valid_eps for eid in p_eids)):
                    want_nums = [int(x) for x in (args.get("episode_numbers") or p_eids) if str(x).isdigit()]
                    want_t = str(args.get("episode_type") or "Episode").lower()
                    resolved = []
                    for wn in want_nums:
                        hits = [k[1] for k, v in valid_eps.items() if k[0] == int(p_sid) and (v[1].lower().startswith(f"{want_t} {wn} ") or v[1].lower() == f"{want_t} {wn}")]
                        if not hits:
                            hits = [k[1] for k, v in valid_eps.items() if k[0] == int(p_sid) and re.search(rf"\b{wn}\b", v[1].split(" - ")[0])]
                        if len(hits) == 1:
                            resolved.append(hits[0])
                    if resolved and len(resolved) == len(want_nums):
                        p_eids = resolved
                        args["episode_ids"] = resolved
                p_aid = args.get("anidb_id")
                if turn < max_turns - 1 and args.get("matched"):
                    reject_msg = None
                    if p_sid is None and p_aid is None:
                        reject_msg = "REJECTED: matched=true requires series_id+episode_ids or anidb_id."
                    elif p_sid is not None and p_eids and any((int(p_sid), eid) not in valid_eps for eid in p_eids):
                        sample = [f"{k[1]} ({v[1]})" for k, v in valid_eps.items() if k[0] == int(p_sid)][:6]
                        reject_msg = f"REJECTED: episode_ids {p_eids} are NOT valid Shoko episode_ids! Pass the FIRST number before '|' (valid IDs for series {p_sid}: {', '.join(sample)})."
                    elif p_sid is not None and p_eids and (int(p_sid), p_eids[0]) in valid_eps and arr_dt_guard:
                        cand_ep_dt = parser.parse_date(valid_eps[(int(p_sid), p_eids[0])][2])
                        if (cand_ep_dt and cand_ep_dt <= today and abs((cand_ep_dt - arr_dt_guard).days) > 60
                                and not _titled_special(int(p_sid), p_eids[0]) and not _day_is_off(int(p_sid), p_eids[0])):
                            date_warned.add((int(p_sid), p_eids[0]))
                            reject_msg = f"REJECTED: That past episode aired {cand_ep_dt}, >60 days from Arr air_date {arr_dt_guard}."
                    elif (file_ep_title and p_sid is not None and p_eids and (int(p_sid), p_eids[0]) in valid_eps
                          and (int(p_sid), p_eids[0]) not in title_warned
                          and ep_title_vs(file_ep_title, int(p_sid), p_eids[0], valid_eps, valid_series) == 0):
                        title_warned.add((int(p_sid), p_eids[0]))
                        alt = sorted(((title_overlap(file_ep_title, v[3]) or 0, k) for k, v in valid_eps.items()), reverse=True)
                        alt = [k for sc, k in alt if sc >= 0.6][:2]
                        if not alt:
                            alt = _find_titled_episode(file_ep_title, parsed_fn.get("title") or "", cache, record_series, record_eps, valid_eps)
                        reject_msg = (f"REJECTED (title check): the file's episode title is '{file_ep_title}' but episode {p_eids[0]} is "
                                      f"'{valid_eps[(int(p_sid), p_eids[0])][3]}'. "
                                      + (f"These known episodes match the title: " + "; ".join(f"series {k[0]} episode_id {k[1]} ({valid_eps[k][0]}: {valid_eps[k][1]})" for k in alt)
                                         if alt else "Search for the episode title (web_search / search_shoko_series) to find the right series; long shows often have later parts as separate AniDB series.")
                                      + " If you have verified it anyway (translated title), submit again.")
                    elif (p_sid is not None and p_eids and tuple(p_eids) not in length_warned and _wrong_length(int(p_sid), p_eids)):
                        length_warned.add(tuple(p_eids))
                        fits = [k for k, d in ep_len.items() if k in valid_eps and d and mi.get("duration_min") and abs(float(d) - float(mi["duration_min"])) <= max(1.0, 0.08 * float(d))]
                        fits.sort(key=lambda k: (k[0] != int(p_sid), -(title_overlap(file_ep_title or arr_title_chk, valid_eps[k][3]) or 0)))
                        reject_msg = (f"REJECTED (length check): {_wrong_length(int(p_sid), p_eids)}. "
                                      + ("Known episodes of this file's length: " + "; ".join(f"series {k[0]} episode_id {k[1]} ({valid_eps[k][0]}: {valid_eps[k][1]}, {float(ep_len[k]):.0f}min)" for k in fits[:5]) + "."
                                         if fits else "None of the episodes seen so far has this file's length: look at the related series or the specials (list_series_episodes with ep_type='Special').")
                                      + " A file that holds several episodes needs all their episode_ids."
                                      + _pair_hint(int(p_sid), p_eids, valid_eps, ep_len, mi) + " If you have verified it anyway, submit again.")
                    elif p_aid is not None and int(p_aid) in valid_anidb and parser.title_year_conflicts(valid_anidb[int(p_aid)], arr_dt_guard):
                        reject_msg = f"REJECTED: '{valid_anidb[int(p_aid)]}' has a year conflicting with Arr air_date {arr_dt_guard}!"
                    if reject_msg:
                        t_rec["calls"].append({"fn": "submit_proposal", "args": args, "result_preview": reject_msg[:350]})
                        messages.append({"role": "tool", "content": reject_msg})
                        continue
                t_rec["calls"].append({"fn": "submit_proposal", "args": args, "result_preview": "recorded"})
                print(f"[AGENT #{file_id} t{turn+1}] submit_proposal({json.dumps(args)[:180]})")
                if (file_ep_title and p_sid is not None and p_eids and (int(p_sid), p_eids[0]) in valid_eps
                        and ep_title_vs(file_ep_title, int(p_sid), p_eids[0], valid_eps, valid_series) == 0):
                    # kept an episode whose title shares nothing with the file's: never confident enough to skip review
                    args["confidence"] = min(int(args.get("confidence") or 0), 60)
                    args["reason"] = (str(args.get("reason") or "") + f" [episode title differs from the file's '{file_ep_title}']").strip()
                if p_sid is not None and p_eids and _wrong_length(int(p_sid), p_eids):
                    args["confidence"] = min(int(args.get("confidence") or 0), 60)
                    args["reason"] = (str(args.get("reason") or "") + f" [{_wrong_length(int(p_sid), p_eids)}]").strip()
                proposal = args
                messages.append({"role": "tool", "content": "recorded"})
                break
            elif fn == "search_anilist_mal":
                res = clients.anilist_search(str(args.get("query") or ""), mapping_idx, cache=cache)
                for m in res:
                    for aid in m.get("anidb_ids") or []:
                        s = clients.shoko_by_anidb(aid, cache=cache)
                        if s:
                            valid_series[s["series_id"]] = s["name"]
                            m["shoko_series_id"] = s["series_id"]
                        else:
                            valid_anidb[int(aid)] = m.get("title_english") or m.get("title_romaji") or f"AniDB #{aid}"
                out = json.dumps(res, ensure_ascii=False) + _with_episodes([m.get("shoko_series_id") for m in res])
            elif fn == "lookup_anime_db":
                res = animedb.describe(str(args.get("title") or ""))
                for h in res.get("entries") or []:
                    if h.get("anidb_id"):
                        s = clients.shoko_by_anidb(h["anidb_id"], cache=cache)
                        if s:
                            valid_series[s["series_id"]] = s["name"]
                            h["shoko_series_id"] = s["series_id"]
                        else:
                            valid_anidb[int(h["anidb_id"])] = h.get("title") or f"AniDB #{h['anidb_id']}"
                out = json.dumps(res, ensure_ascii=False) + _with_episodes([h.get("shoko_series_id") for h in res.get("entries") or []])
            elif fn == "reference_episodes":
                res = animedb.kitsu_episodes(anidb_id=int(args.get("anidb_id") or 0) or None, ep_min=args.get("ep_min"), ep_max=args.get("ep_max"))
                here = clients.shoko_by_anidb(int(args.get("anidb_id") or 0), cache=cache) if args.get("anidb_id") else None
                if here:
                    valid_series[here["series_id"]] = here["name"]
                out = json.dumps(res, ensure_ascii=False)[:3000] + _with_episodes([(here or {}).get("series_id")])
            elif fn == "web_search":
                res = clients.searxng_search(str(args.get("query") or ""), mapping_idx, cache=cache)
                for r in res:
                    for aid in r.get("anidb_ids") or []:
                        s = clients.shoko_by_anidb(aid, cache=cache)
                        if s:
                            valid_series[s["series_id"]] = s["name"]
                        else:
                            valid_anidb[int(aid)] = r.get("title") or f"AniDB #{aid}"
                out = json.dumps(res, ensure_ascii=False)
            elif fn == "search_shoko_series":
                res = clients.shoko_search_series(str(args.get("query") or ""), local_only=True, cache=cache)
                record_series(res)
                out = json.dumps(res, ensure_ascii=False)
            elif fn == "search_anidb_global":
                res = clients.shoko_search_series(str(args.get("query") or ""), local_only=False, cache=cache)
                record_global(res)
                out = json.dumps(res, ensure_ascii=False)
            elif fn == "import_anidb_series":
                aid = int(args["anidb_id"])
                existing_s = clients.shoko_by_anidb(aid, cache=cache)
                if existing_s:
                    new_sid, new_name = existing_s["series_id"], existing_s["name"]
                    valid_series[new_sid] = new_name
                    new_eps = clients.shoko_list_episodes(new_sid, cache=cache)
                    record_eps(new_sid, new_eps)
                    compact = [_ep_line(e) for e in new_eps[:30]]
                    out = f"ALREADY LOCAL series_id={new_sid} ({new_name}), total_eps={len(new_eps)}:\n" + "\n".join(compact)
                elif aid not in valid_anidb:
                    out = json.dumps({"error": f"AniDB #{aid} was not returned by any search tool"})
                elif imports_used >= 2:
                    out = json.dumps({"error": "Max 2 auto-imports per file reached"})
                else:
                    try:
                        imports_used += 1
                        config.set_state(progress=f"Auto-importing AniDB #{aid} into Shoko...")
                        new_sid, new_name = clients.shoko_ensure_anidb_series(aid, cache=cache)
                        imported_any = True
                        valid_series[new_sid] = new_name
                        new_eps = clients.shoko_list_episodes(new_sid, cache=cache)
                        record_eps(new_sid, new_eps)
                        compact = [_ep_line(e) for e in new_eps[:30]]
                        out = f"IMPORTED local series_id={new_sid} ({new_name}), total_eps={len(new_eps)}:\n" + "\n".join(compact)
                    except Exception as ex:
                        out = json.dumps({"error": f"Import failed for AniDB #{aid}: {ex}"})
            elif fn == "get_related_anidb":
                res = clients.shoko_related_anidb(args.get("anidb_id"), cache=cache)
                for r in res:
                    if r.get("shoko_id"):
                        valid_series[int(r["shoko_id"])] = r["title"]
                    elif r.get("anidb_id"):
                        valid_anidb[int(r["anidb_id"])] = r["title"]
                out = json.dumps(res, ensure_ascii=False)
            elif fn == "list_series_episodes":
                sid = int(args["series_id"])
                eps = clients.shoko_list_episodes(sid, search=str(args.get("search") or ""), ep_min=args.get("ep_min"), ep_max=args.get("ep_max"), ep_type=args.get("ep_type"), cache=cache)
                record_eps(sid, eps)
                compact = [_ep_line(e) for e in eps[:25]]
                out = f"total={len(eps)} showing={len(compact)}\n" + "\n".join(compact)
            else:
                out = json.dumps({"error": f"unknown tool {fn}"})
            t_rec["calls"].append({"fn": fn, "args": args, "result_preview": str(out)[:350]})
            print(f"[AGENT #{file_id} t{turn+1}] {fn}({json.dumps(args)[:120]}) -> {str(out)[:120]}")
            messages.append({"role": "tool", "content": out})

        if proposal is not None:
            break

    empty = {"series_id": None, "series_name": None, "episode_ids": [], "anidb_id": None, "range_start": None, "range_end": None, "episode_label": None, "confidence": 0, "source": "AI Agent", "meta_flag": ""}
    if not proposal:
        return {**empty, "meta_flag": "wrong_metadata" if arr_warning else "", "reason": (f"[Arr Check: {arr_warning}] " if arr_warning else "") + "Agent returned no proposal"}, imported_any

    mflag = str(proposal.get("metadata_flag") or "ok")
    mflag_out = "" if mflag not in ("early_release", "wrong_metadata") else mflag

    sid = proposal.get("series_id")
    eids = [int(x) for x in (proposal.get("episode_ids") or ([proposal["episode_id"]] if proposal.get("episode_id") else [])) if x is not None]
    if proposal.get("matched") and eids and (sid is None or not all((int(sid), eid) in valid_eps for eid in eids)):
        # the model named verified episodes but left out (or garbled) their series: the episodes identify it
        owners = {s for (s, e) in valid_eps if e in eids}
        if len(owners) == 1 and all((next(iter(owners)), eid) in valid_eps for eid in eids):
            sid = next(iter(owners))
    if proposal.get("matched") and sid is not None and eids and int(sid) in valid_series and not all((int(sid), eid) in valid_eps for eid in eids):
        record_eps(int(sid), clients.shoko_list_episodes(int(sid), cache=cache))   # right, but it stood in no list it was shown
    if proposal.get("matched") and sid is not None and eids and all((int(sid), eid) in valid_eps for eid in eids):
        sid = int(sid)
        ep_dt = parser.parse_date(valid_eps[(sid, eids[0])][2])
        if arr_dt_guard and ep_dt and ep_dt <= today and abs((ep_dt - arr_dt_guard).days) > 60 and not _titled_special(sid, eids[0]) and _day_is_off(sid, eids[0]):
            mflag_out = "wrong_metadata"
            proposal["confidence"] = min(80, int(proposal.get("confidence") or 0))
            proposal["reason"] = str(proposal.get("reason") or "") + f" [WARN: Sonarr's day {arr_dt_guard}, AniDB's {ep_dt}; the length fits]"
        elif arr_dt_guard and ep_dt and ep_dt <= today and abs((ep_dt - arr_dt_guard).days) > 60 and not _titled_special(sid, eids[0]):
            return {**empty, "meta_flag": "wrong_metadata", "confidence": 10, "reason": f"Blocked wrong-season hallucination: proposed local ep aired {ep_dt} vs Arr air_date {arr_dt_guard}"}, imported_any
        if not mflag_out and ((ep_dt and (ep_dt - today).days > 1) or (arr_dt_chk and (arr_dt_chk - today).days > 1) or (ep_dt and arr_dt_chk and (ep_dt - arr_dt_chk).days > 7)):
            mflag_out = "early_release"
        sname = valid_series.get(sid) or valid_eps[(sid, eids[0])][0]
        labels = [valid_eps[(sid, eid)][1] for eid in eids]
        is_dup = any(valid_eps[(sid, eid)][4] for eid in eids)
        conf = max(0, min(100, int(proposal.get("confidence") or 0)))
        rsn = str(proposal.get("reason") or "")[:1000]
        if arr_warning:
            if not mflag_out:
                mflag_out = "wrong_metadata"
            rsn = f"[Arr Check: {arr_warning}] " + rsn
        if is_dup:
            # a file 2x+ the episode's length for an episode that already has a file is a compilation/omnibus or a
            # film, not a second copy of that episode: no match rather than a duplicate link
            try:
                ep_min = next((x.get("duration_min") for x in clients.shoko_list_episodes(sid, cache=cache) if int(x["episode_id"]) == eids[0]), None)
            except Exception:
                ep_min = None
            if _check_runtime_flag(mi, ep_min) and str(_check_runtime_flag(mi, ep_min)).startswith("Runtime") and "x expected" in str(_check_runtime_flag(mi, ep_min)):
                return {**empty, "meta_flag": "wrong_metadata", "confidence": 0,
                        "reason": f"Not this episode: {_check_runtime_flag(mi, ep_min)}, and the episode already has its file (an omnibus/recap or a film)"}, imported_any
            conf, mflag_out = min(conf, 65), "wrong_metadata"
            rsn = "[DUPLICATE — episode already has a file in Shoko] " + _dup_verdict(file_id, rel_path, eids[0], cache) + rsn
        return {
            "series_id": sid, "series_name": sname, "episode_ids": eids,
            "anidb_id": None, "range_start": None, "range_end": None,
            "episode_label": " + ".join(labels), "confidence": conf,
            "source": "AI Agent (Dup!)" if is_dup else "AI Agent",
            "meta_flag": mflag_out, "reason": rsn,
        }, imported_any

    aid = proposal.get("anidb_id")
    if proposal.get("matched") and aid is not None and sid is None and str(aid).isdigit() and clients.shoko_by_anidb(int(aid), cache=cache):
        valid_anidb.setdefault(int(aid), clients.shoko_by_anidb(int(aid), cache=cache)["name"])   # it is in Shoko already: no invention
    r_start = parser.normalize_range_val(proposal.get("range_start"))
    r_end = parser.normalize_range_val(proposal.get("range_end")) or r_start
    if proposal.get("matched") and aid is not None and not r_start and sid is None and eids and len(eids) <= 3 \
            and all(0 < e < 1000 for e in eids) and not any(e2 in eids for (_, e2) in valid_eps):
        # a new AniDB entry with the episode NUMBER put where the episode id goes ('aid=16911, eids=[1]' for a film):
        # those numbers are the range
        r_start, r_end = str(min(eids)), str(max(eids))
    if proposal.get("matched") and aid is not None and int(aid) in valid_anidb and r_start:
        aid = int(aid)
        atitle = valid_anidb[aid]
        if parser.title_year_conflicts(atitle, arr_dt_guard):
            return {**empty, "meta_flag": "wrong_metadata", "confidence": 10, "reason": f"Blocked wrong-year AniDB proposal: '{atitle}' conflicts with Arr air_date {arr_dt_guard}"}, imported_any
        rng = r_start if r_start == r_end else f"{r_start}-{r_end}"
        rsn = str(proposal.get("reason") or "")[:1000]
        if arr_warning:
            if not mflag_out:
                mflag_out = "wrong_metadata"
            rsn = f"[Arr Check: {arr_warning}] " + rsn
        return {
            "series_id": None, "series_name": atitle, "episode_ids": [],
            "anidb_id": aid, "range_start": r_start, "range_end": r_end,
            "episode_label": f"Range {rng} (imports AniDB #{aid} on Approve)",
            "confidence": max(0, min(100, int(proposal.get("confidence") or 0))),
            "source": "AI + New AniDB", "meta_flag": mflag_out, "reason": rsn,
        }, imported_any

    if not proposal.get("matched") and not mflag_out and (arr_warning or any(w in (proposal.get("reason") or "").lower() for w in ("wrong", "incorrect", "mismatch", "conflict"))):
        mflag_out = "wrong_metadata"
    rsn = str(proposal.get("reason") or "No confident match found")[:1000] if not proposal.get("matched") else f"Rejected unverified ID/range (sid={sid}, eids={eids}, aid={aid})"
    if arr_warning:
        rsn = f"[Arr Check: {arr_warning}] " + rsn
    return {**empty, "meta_flag": mflag_out, "confidence": min(40, max(0, int(proposal.get("confidence") or 0))) if not proposal.get("matched") else 0, "reason": rsn}, imported_any


def approve_proposal_row(r):
    fid = int(r["file_id"])
    eids = json.loads(r["episode_ids_json"]) if r["episode_ids_json"] else ([int(r["episode_id"])] if r["episode_id"] else [])
    if eids:
        http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Link", payload={"EpisodeIDs": eids})
        return f"Linked File #{fid} -> {r['series_name']} ({r['episode_label']})"
    if r["anidb_id"] and r["range_start"]:
        sid, sname = clients.shoko_ensure_anidb_series(int(r["anidb_id"]))
        rs, re_ = r["range_start"], r["range_end"] or r["range_start"]
        http_pool.shoko_req("POST", f"/api/v3/File/{fid}/LinkFromSeries", payload={"SeriesID": sid, "RangeStart": rs, "RangeEnd": re_})
        return f"Imported AniDB #{r['anidb_id']} (Shoko #{sid}) & linked File #{fid} -> {sname} ({rs})"
    raise RuntimeError("No episode_ids or anidb_id range on proposal")


def _persist_result(fid, rel_path, filename, match, row_status, row_source, trace_obj, dumped_ids):
    eids = match.get("episode_ids") or []
    first_eid = eids[0] if eids else None
    av_ts = time.strftime("%Y-%m-%d %H:%M") if fid in dumped_ids else None
    with db.db_conn() as c:
        c.execute("""
        INSERT INTO proposals (file_id, rel_path, filename, series_id, series_name, episode_id, episode_ids_json, anidb_id, range_start, range_end, episode_label, confidence, source, meta_flag, reason, status, avdumped_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(file_id) DO UPDATE SET
          rel_path=excluded.rel_path, filename=excluded.filename,
          series_id=excluded.series_id, series_name=excluded.series_name,
          episode_id=excluded.episode_id, episode_ids_json=excluded.episode_ids_json,
          anidb_id=excluded.anidb_id, range_start=excluded.range_start, range_end=excluded.range_end,
          episode_label=excluded.episode_label, confidence=excluded.confidence,
          source=excluded.source, meta_flag=excluded.meta_flag, reason=excluded.reason, status=excluded.status,
          avdumped_at=COALESCE(proposals.avdumped_at, excluded.avdumped_at), updated_at=CURRENT_TIMESTAMP
        """, (fid, rel_path, filename, match["series_id"], match["series_name"], first_eid, json.dumps(eids), match.get("anidb_id"), match.get("range_start"), match.get("range_end"), match["episode_label"], match["confidence"], row_source, match.get("meta_flag") or "", match["reason"], row_status, av_ts))
        c.execute("INSERT OR REPLACE INTO traces (file_id, trace_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)", (fid, json.dumps(trace_obj, ensure_ascii=False)))
        c.execute("DELETE FROM traces WHERE file_id NOT IN (SELECT file_id FROM traces ORDER BY updated_at DESC LIMIT 200)")


_RE_FILE_SE = re.compile(r"S(\d{1,2})E(\d{1,4})(?:\s*-\s*(\d{1,4}))?", re.I)
_RE_GENERIC_LABEL = re.compile(r"^Episode (\d+) - (?:Episode \d+|TBA|TBD)?$", re.I)


def _posters_summary():
    from . import posters as _p
    try:
        s = _p.summary()
        s["recent"] = [{"series": r["name"], "status": r["status"], "to": (r["detail"].get("applied") or r["detail"].get("best") or {}).get("source"),
                        "size": f"{(r['detail'].get('ref') or {}).get('w')} -> {(r['detail'].get('applied') or r['detail'].get('best') or {}).get('w')}",
                        "similarity": (r["detail"].get("applied") or r["detail"].get("best") or {}).get("sim")} for r in _p.rows(limit=25)]
        return s
    except Exception as ex:
        return {"error": str(ex)[:200]}


def _groups_summary():
    from . import groups as _g
    try:
        rows = _g.fix_rows(limit=60)
        return {"last": _g.last_result(),
                "suggestions": [{"kind": r["kind"], "safe": bool(r["safe"]), "status": r["status"], "series": r["title"],
                                 "from": (r["detail"] or {}).get("from_name"), "to": (r["detail"] or {}).get("to_name"), "reason": r["reason"][:160],
                                 **({"ai": (r["detail"] or {})["ai"]} if (r["detail"] or {}).get("ai") else {})} for r in rows[:60]],
                "layout": _g.layout_snapshot() or "run Check Groups to capture your collection layout",
                "house_rules": _g.house_rules_summary(), "sources": _g.sources_status(), "ai_track_record": _g.ai_track_record(),
                "reasoning_model": _g.reasoning_model_status()}
    except Exception as e:
        return {"error": str(e)[:120]}


def _anidb_corrections(limit=40):
    """Links this app made that AniDB later contradicted: the matcher's real error rate."""
    try:
        with db.db_conn() as c:
            rows = [dict(r) for r in c.execute("SELECT file_id, rel_path, prev_episode, prev_source, new_series, new_episode, created_at FROM feedback_log WHERE action='anidb_corrected' ORDER BY id DESC LIMIT ?", (limit,))]
            agreed = c.execute("SELECT count(*) FROM proposals WHERE meta_flag='anidb_agrees'").fetchone()[0]
        return {"agreed": agreed, "corrected": len(rows), "items": rows}
    except Exception:
        return {}


def _verify_result():
    from . import verify
    r = verify.last_result()
    return r if r.get("ran_at") else "not run yet: click 'Verify Fixes' in the Arr Guard tab"


def _suspect_generic_links(limit=40):
    """Linked files whose Shoko episode only has a placeholder title and whose number disagrees with the
    filename (SxxEyy / absolute). These are the date-only mismatches from before v8.3."""
    out = []
    try:
        with db.db_conn() as c:
            rows = c.execute("SELECT file_id, rel_path, episode_label, source, status FROM proposals WHERE status IN ('approved','pending') AND source LIKE 'IDs+Arr%'").fetchall()
    except Exception:
        return out
    for r in rows:
        m_l = _RE_GENERIC_LABEL.match((r["episode_label"] or "").strip())
        m_f = _RE_FILE_SE.search(os.path.basename(r["rel_path"] or ""))
        if not m_l or not m_f:
            continue
        nums = {int(m_f.group(2))} | ({int(m_f.group(3))} if m_f.group(3) else set())
        if int(m_l.group(1)) not in nums:
            out.append({"file_id": r["file_id"], "status": r["status"], "rel_path": r["rel_path"], "linked_to": r["episode_label"], "source": r["source"]})
        if len(out) >= limit:
            break
    return out


def _apply_undo_memory(fid, match):
    """User undid this exact file->episode link before: keep it out of auto/bulk approval."""
    try:
        with db.db_conn() as c:
            undone = {r["prev_episode"] for r in c.execute("SELECT prev_episode FROM feedback_log WHERE action='undo' AND file_id=?", (int(fid),))}
    except Exception:
        return match
    if match.get("episode_label") and match["episode_label"] in undone:
        match = dict(match)
        match["confidence"] = min(int(match.get("confidence") or 0), 60)
        match["meta_flag"] = match.get("meta_flag") or "user_undone"
        match["reason"] = f"[You undid this exact link before: check it] {match.get('reason') or ''}"
    return match


def sweep_pending_tier1():
    """Pending proposals the auto rule now covers (deterministic 98%+, early streaming drops included) are linked
    without waiting for a rescan. Never one you undid before. -> number linked"""
    if db.get_setting("auto_approve_tier1", "true").lower() != "true":
        return 0
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM proposals WHERE status='pending' AND confidence >= 98 "
                                           "AND COALESCE(meta_flag,'') IN ('', 'early_release')").fetchall()]
    done, used = 0, set()
    for r in rows:
        if r.get("source") not in config.TIER1_SOURCES:
            continue
        try:
            eids = [int(x) for x in json.loads(r.get("episode_ids_json") or "[]")] or ([int(r["episode_id"])] if r.get("episode_id") else [])
        except Exception:
            continue
        m = {"source": r["source"], "confidence": r["confidence"], "meta_flag": r.get("meta_flag") or "", "episode_ids": eids,
             "series_id": r.get("series_id"), "series_name": r.get("series_name") or "", "episode_label": r.get("episode_label") or ""}
        st, src, ok = _maybe_auto_approve(int(r["file_id"]), m, True, used, None)
        if ok:
            with db.db_conn() as c:
                c.execute("UPDATE proposals SET status=?, source=?, updated_at=CURRENT_TIMESTAMP WHERE file_id=?", (st, src, int(r["file_id"])))
            done += 1
    return done


def _sure_ai_match(fid, match, cache=None):
    """An AI match you allowed to be linked without you (off unless you turn it on): 95% sure, one free episode, and the file
    is as long as AniDB says it is. Never against a warning: told that Saint Seiya S03E05 was the 2024 remake, the AI called
    the warning mistaken and was 100% sure. And only specials and films: a regular episode the exact rules couldn't place
    has something wrong with it. -> bool"""
    why, name = str(match.get("reason") or ""), str(match.get("_file") or "")
    if match.get("meta_flag") or re.search(r"\[Arr Check|title differs|\[DUPLICATE|WARN", why) or not name or re.search(r"(?<![A-Za-z0-9])S0*[1-9]\d*E\d", name, re.I):
        return False
    if match.get("source") != "AI Agent" or db.get_setting("ai_auto_sure", "false").lower() != "true" or not match.get("series_id") or len(match.get("episode_ids") or []) != 1:
        return False
    dur = float((clients.shoko_mediainfo(fid, cache=cache) or {}).get("duration_min") or 0)
    e = next((x for x in clients.shoko_list_episodes(match["series_id"], cache=cache) if x["episode_id"] == int(match["episode_ids"][0])), None)
    want = float((e or {}).get("duration_min") or 0)
    if not (e and not e.get("has_file") and dur and want and abs(dur - want) <= max(2.0, 0.1 * want)):
        return False
    from . import selfdoubt
    why = selfdoubt.look(match, match.get("_hint"), {"duration_min": dur}, cache=cache) if match.get("_hint") else []
    if why:
        print(f"[MATCH] #{fid}: the AI is sure, but {'; '.join(why)}: left for you")
    return not why


def _maybe_auto_approve(fid, match, auto_tier1, used_eids_batch, cache):
    # An early streaming drop (CR/AMZN a week before TVDB's date) matched deterministically at 98%+ by episode number
    # and air date, or by a unique episode title, is linked like any other: these sat in Pending a day each
    # (Marronnier S01E12, A Tale of the Secret Saint S01E13). A wrong guess still shows up when AniDB hashes it.
    row_status, row_source = "pending", match["source"]
    eids = match.get("episode_ids") or []
    if auto_tier1 and (row_source in config.TIER1_SOURCES or _sure_ai_match(fid, match, cache)) and match["confidence"] >= 95 and (row_source == "AI Agent" or match["confidence"] >= 98) and (match.get("meta_flag") or "") in ("", "early_release") and eids and not any(e in used_eids_batch for e in eids):
        try:
            http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Link", payload={"EpisodeIDs": eids})
            used_eids_batch.update(eids)
            if cache and match.get("series_id"):
                cache.mark_episodes_linked(match["series_id"], eids)
            row_status, row_source = "approved", f"{row_source} (Auto)"
            msg = f"#{fid} {match['series_name']} | {match['episode_label']}"
            print(f"[AUTO-APPROVED {msg}]")
            config.diag_log("AUTO", msg)
            return row_status, row_source, True
        except Exception as ex:
            print(f"[WARN] Auto-approve failed for #{fid}: {ex}")
    return row_status, row_source, False


def _shoko_has_file(fname):
    try:
        data = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(fname, safe='')}", timeout=10)
        items = data.get("List", []) if isinstance(data, dict) else (data or [])
        return len(items) > 0
    except Exception:
        return False


def _shoko_hash_busy():
    try:
        data = http_pool.shoko_req("GET", "/api/v3/Queue/Items?pageSize=20&showAll=false", timeout=5)
        items = data.get("List", []) if isinstance(data, dict) else (data or [])
        return sum(1 for it in items if any(k in str(it.get("Type") or it.get("Key") or "").lower() for k in ("hash", "process", "import")))
    except Exception:
        return 0


def _webhook_waiter():
    start = time.time()
    max_wait = config.WEBHOOK_MAX_WAIT_SEC
    while True:
        time.sleep(5)
        now = time.time()
        with _wh_lock:
            since_last = now - _wh_state["last_ts"]
            files = dict(_wh_state["files"])
            label = _wh_state["label"]
            fb_wait = _wh_state["fallback_wait"]
        elapsed = int(now - start)

        if since_last < 15:
            if not config.get_state_snapshot().get("running"):
                config.set_state(stage="webhook", cur=0, total=len(files), op_started=start, sub=f"Debouncing ({len(files)} file(s))", progress=f"Webhook ({label}) — debouncing ({len(files)} file(s))...")
            continue

        pending = [fn for fn in files if not _shoko_has_file(fn)]
        busy_q = _shoko_hash_busy()

        if not files and elapsed < fb_wait and busy_q == 0:
            if not config.get_state_snapshot().get("running"):
                config.set_state(stage="webhook", cur=elapsed, total=fb_wait, op_started=start, sub="Waiting for Shoko hash...", progress=f"Webhook ({label}) — waiting {fb_wait - elapsed}s...")
            continue

        if (pending or busy_q > 0) and elapsed < max_wait:
            if not config.get_state_snapshot().get("running"):
                mins, secs = divmod(elapsed, 60)
                t_str = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
                if pending:
                    config.set_state(stage="webhook", cur=len(files) - len(pending), total=len(files) if len(files) > 1 else 0, op_started=start, sub=f"Hashing {pending[0][:55]} ({t_str})", progress=f"Waiting for Shoko to hash {len(pending)}/{len(files)} file(s) [{t_str}]...")
                else:
                    config.set_state(stage="webhook", cur=0, total=0, op_started=start, sub=f"{busy_q} Shoko hash/process job(s) active", progress=f"Waiting for Shoko queue ({busy_q} job(s)) [{t_str}]...")
            time.sleep(5)
            continue

        if files and not pending:
            if not config.get_state_snapshot().get("running"):
                config.set_state(stage="webhook", cur=len(files), total=len(files), op_started=start, sub="Waiting 15s for AniDB lookup...", progress=f"Shoko finished hashing {len(files)} file(s) — waiting 15s for AniDB...")
            time.sleep(15)

        with _wh_lock:
            for fn in files:
                _wh_state["files"].pop(fn, None)
            if _wh_state["files"]:
                start = time.time()
                continue
            _wh_state["thread"] = None
        break

    jobs.submit("scan", "Scan new files (Shoko finished hashing)", run_scan, False)


def schedule_webhook_scan(source_label="arr", delay_sec=None, filenames=None):
    with _wh_lock:
        _wh_state["label"] = source_label
        _wh_state["last_ts"] = time.time()
        _wh_state["fallback_wait"] = config.WEBHOOK_DELAY_SEC if delay_sec is None else max(5, int(delay_sec))
        for fn in (filenames or []):
            bn = os.path.basename(str(fn).replace("\\", "/")).strip()
            if bn:
                _wh_state["files"][bn] = True
        t = _wh_state["thread"]
        if t is None or not t.is_alive():
            t = threading.Thread(target=_webhook_waiter, daemon=True)
            _wh_state["thread"] = t
            t.start()
    if not config.get_state_snapshot().get("running"):
        config.set_state(stage="webhook", cur=0, total=0, op_started=time.time(), sub=source_label, progress=f"Webhook ({source_label}) received — waiting for Shoko hash...")


def _stale_duplicate_proposals():
    """Pending proposals held back as '[DUPLICATE — episode already has a file]' whose episode no longer has any
    file (the other copy was deleted or moved to Radarr): matched again, without the stale penalty. -> {file_id}"""
    out = set()
    try:
        with db.db_conn() as c:
            rows = [dict(r) for r in c.execute("SELECT file_id, episode_ids_json FROM proposals WHERE status='pending' AND reason LIKE '[DUPLICATE%'")]
        for r in rows[:60]:
            eids = json.loads(r["episode_ids_json"] or "[]")
            if not eids:
                continue
            others = 0
            for eid in eids:
                ep = http_pool.shoko_req("GET", f"/api/v3/Episode/{int(eid)}?includeFiles=true", timeout=20) or {}
                others += sum(1 for f in ep.get("Files") or [] if int(f.get("ID") or 0) != int(r["file_id"]))
            if not others:
                out.add(int(r["file_id"]))
    except Exception as ex:
        print(f"[WARN] stale duplicate check: {ex}")
    return out


REDO_PER_SCAN = 2


def _share_out(unmatched, old, limit=REDO_PER_SCAN):
    """New files all go to the AI; of those it has judged before and a new version asks again, a few per scan: eight of them took an
    hour and the hunt waited behind them. -> (for this scan, [file ids for the next ones])"""
    again = [u for u in unmatched if u[0] in old]
    later = {u[0] for u in again[limit:]}
    return [u for u in unmatched if u[0] not in later], sorted(later)


def run_scan(force_rescan_pending=False):
    if not config.scan_lock.acquire(blocking=False):
        return False
    used_llm = False
    scan_t0 = time.time()
    try:
        config.set_state(running=True, last_error=None, stage="scan_det", cur=0, total=0, sub="Checking manual links...", op_started=scan_t0, progress="Running tiered AniDB hash check on manually linked files...")
        manual_id_set = set()
        try:
            ml_total, ml_queued, manual_id_set = clients.rescan_manual_links(force_all=False)
            if ml_queued:
                print(f"[MANUAL-UPGRADE] Tiered check queued {ml_queued}/{ml_total} manual link(s)")
        except Exception as e:
            print(f"[WARN] Manual-link rescan skipped: {e}")

        config.set_state(progress="Loading unrecognized files...")
        files = clients.get_shoko_files("Unrecognized")
        unrec_id_set = {int(f["ID"]) for f in files}
        try:
            for _fid in (clients.detect_anidb_graduations(manual_id_set, unrec_id_set) or []):
                audit.queue_file_audit(_fid)
        except Exception as e:
            print(f"[WARN] AniDB graduation check failed: {e}")

        if files and config.PRE_RESCAN_COOLDOWN_HOURS > 0:
            now = int(time.time())
            rc_cut = now - int(config.PRE_RESCAN_COOLDOWN_HOURS * 3600)
            with db.db_conn() as c:
                last_rc = {r["file_id"]: r["rescanned_at"] for r in c.execute("SELECT file_id, rescanned_at FROM pre_rescan_log")}
                skip_ids = {r["file_id"] for r in c.execute("SELECT file_id FROM proposals WHERE status IN ('approved','ignored','anidb_upgraded')")}
            need_rc = [int(f["ID"]) for f in files if int(f["ID"]) not in skip_ids and last_rc.get(int(f["ID"]), 0) < rc_cut]
            if need_rc:
                queued_rc = []
                for fid in need_rc[:25]:
                    try:
                        http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Rescan?priority=true")
                        queued_rc.append((fid, now))
                    except Exception as e:
                        print(f"[WARN] Pre-rescan failed for File #{fid}: {e}")
                if queued_rc:
                    with db.db_conn() as c:
                        c.executemany("INSERT OR REPLACE INTO pre_rescan_log (file_id, rescanned_at) VALUES (?, ?)", queued_rc)
                    wait_s = min(60, max(12, len(queued_rc) * 4))
                    for rem in range(wait_s, 0, -2):
                        config.set_state(stage="webhook", cur=wait_s - rem, total=wait_s, sub=f"AniDB pre-rescan ({rem}s remaining)", progress=f"Pre-rescanning {len(queued_rc)} file(s) on AniDB ({rem}s remaining)...")
                        time.sleep(min(2, rem))
                    files = clients.get_shoko_files("Unrecognized")

        if config.AUTO_AVDUMP and files:
            with db.db_conn() as c:
                already_dumped = {r["file_id"] for r in c.execute("SELECT file_id FROM avdump_log")}
            dumped_rows, now = [], int(time.time())
            for f in files:
                fid = int(f["ID"])
                if fid in already_dumped:
                    continue
                try:
                    http_pool.shoko_req("POST", f"/api/v3/File/{fid}/AVDump?priority=false&immediate=false")
                    dumped_rows.append((fid, now))
                except Exception as e:
                    print(f"[WARN] AVDump queue failed for File #{fid}: {e}")
            if dumped_rows:
                with db.db_conn() as c:
                    c.executemany("INSERT OR REPLACE INTO avdump_log (file_id, dumped_at) VALUES (?, ?)", dumped_rows)
                    c.executemany("UPDATE proposals SET avdumped_at=CURRENT_TIMESTAMP WHERE file_id=?", [(fid,) for fid, _ in dumped_rows])
                print(f"[AVDUMP] Queued {len(dumped_rows)} new unrecognized file(s) for AVDump")

        config.set_state(progress="Loading AniBridge mappings & *Arr metadata...")
        arr_idx = clients.ArrIndex()
        mappings.MAPPINGS.refresh_if_needed()
        mapping_idx = mappings.MAPPINGS
        cache = clients.ScanCache()
        auto_tier1 = db.get_setting("auto_approve_tier1", "true").lower() == "true"

        with db.db_conn() as c:
            existing = {r["file_id"]: r["status"] for r in c.execute("SELECT file_id, status FROM proposals")}
            dumped_ids = {r["file_id"] for r in c.execute("SELECT file_id FROM avdump_log")}

        stale_dups = set(_stale_duplicate_proposals()) | _unmatched_to_retry()
        # New matching logic: pending proposals were decided by an older version and nobody has reviewed them yet,
        # so decide them again once (v10.37 found 8 files still waiting on v10.34 proposals the new rules settle).
        logic_ver = db.get_setting("pending_logic_version", "")
        redo_pending = logic_ver != config.MATCH_LOGIC_VERSION
        try:
            redo_left = {int(x) for x in json.loads(db.get_setting("pending_redo_left", "[]") or "[]")}
        except Exception:
            redo_left = set()
        active_ids, to_process = set(), []
        for f in files:
            fid = int(f["ID"])
            active_ids.add(fid)
            st = existing.get(fid)
            if st in ("approved", "ignored", "anidb_upgraded"):
                continue
            if st == "pending" and not force_rescan_pending and not redo_pending and fid not in stale_dups and fid not in redo_left:
                continue
            locs = f.get("Locations") or []
            rel_path = (locs[0].get("RelativePath") or locs[0].get("AbsolutePath") or f"File#{fid}") if locs else f"File#{fid}"
            to_process.append((fid, rel_path, os.path.basename(rel_path.replace("\\", "/"))))

        to_process.sort(key=lambda x: x[1].lower())
        if redo_pending:
            n_redo = sum(1 for fid, _, _ in to_process if existing.get(fid) == "pending")
            if n_redo:
                print(f"[SCAN] Matching logic changed ({logic_ver or 'unknown'} -> {config.MATCH_LOGIC_VERSION}): re-deciding {n_redo} pending proposal(s)")
            db.set_setting("pending_logic_version", config.MATCH_LOGIC_VERSION)
        with db.db_conn() as c:
            stale_pending = [(fid,) for fid, st in existing.items() if st == "pending" and fid not in active_ids]
            if stale_pending:
                c.executemany("DELETE FROM proposals WHERE file_id=?", stale_pending)

        if redo_left and not to_process:
            db.set_setting("pending_redo_left", "[]")
        total = len(to_process)
        det_count, ai_count, auto_linked = 0, 0, 0
        if total > 0:
            unmatched, used_eids_batch, pass1_imported, doubts = [], set(), False, {}
            for idx, (fid, rel_path, filename) in enumerate(to_process, 1):
                config.set_state(stage="scan_det", cur=idx, total=total, sub=filename[:70], progress=f"[Pass 1/2 Deterministic {idx}/{total}] {filename[:55]}")
                t0 = time.time()
                path_ids = parser.extract_path_ids(rel_path)
                arr_hint = arr_idx.lookup(rel_path, filename, path_ids)
                mi = clients.shoko_mediainfo(fid, cache=cache) if arr_hint else None
                if arr_hint:
                    arr_warn = audit.validate_arr_source(arr_hint, filename, mi)
                    if arr_warn:
                        arr_hint["arr_warning"] = arr_warn
                candidates, id_verified, global_unadded, anilist_hits = gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=cache)
                match, did_import = try_deterministic_match(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
                if match is None and not arr_hint:
                    match = try_path_match(rel_path, filename, path_ids, mapping_idx, cache=cache)
                if did_import:
                    pass1_imported = True
                if _doubtful(match, arr_hint):
                    doubts[fid], match = match, None
                elif _self_doubt(match, arr_hint, mi, rel_path, cache):
                    doubts[fid], match = _self_doubt(match, arr_hint, mi, rel_path, cache), None
                if match is not None:
                    det_count += 1
                    match = _apply_undo_memory(fid, match)
                    match["_file"] = filename
                    row_status, row_source, did_auto = _maybe_auto_approve(fid, match, auto_tier1, used_eids_batch, cache)
                    if did_auto:
                        auto_linked += 1
                    elapsed = round(time.time() - t0, 2)
                    trace_obj = {"file_id": fid, "rel_path": rel_path, "elapsed_s": elapsed, "status": row_status, "path_ids": path_ids, "arr_hint": arr_hint, "id_verified": id_verified, "local_candidates": candidates, "global_unadded": global_unadded[:15], "anilist_hits": anilist_hits[:6], "agent_turns": [], "final_match": match}
                    _persist_result(fid, rel_path, filename, match, row_status, row_source, trace_obj, dumped_ids)
                    print(f"[RESULT #{fid}] {match['confidence']}% ({row_source}) [{row_status}] -> {match['series_name']} | {match['episode_label']} [{elapsed}s]")
                else:
                    unmatched.append((fid, rel_path, filename, path_ids, arr_hint, mi, candidates, id_verified, global_unadded, anilist_hits))

            if pass1_imported and unmatched:
                still = []
                for fid, rel_path, filename, path_ids, arr_hint, mi, _, _, _, _ in unmatched:
                    t0 = time.time()
                    candidates, id_verified, global_unadded, anilist_hits = gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=cache)
                    match, _ = try_deterministic_match(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
                    if _doubtful(match, arr_hint):
                        doubts[fid], match = match, None
                    elif _self_doubt(match, arr_hint, mi, rel_path, cache):
                        doubts[fid], match = _self_doubt(match, arr_hint, mi, rel_path, cache), None
                    if match is not None:
                        det_count += 1
                        match = _apply_undo_memory(fid, match)
                        match["_file"] = filename
                        row_status, row_source, did_auto = _maybe_auto_approve(fid, match, auto_tier1, used_eids_batch, cache)
                        if did_auto:
                            auto_linked += 1
                        elapsed = round(time.time() - t0, 2)
                        trace_obj = {"file_id": fid, "rel_path": rel_path, "elapsed_s": elapsed, "status": row_status, "path_ids": path_ids, "arr_hint": arr_hint, "id_verified": id_verified, "local_candidates": candidates, "global_unadded": global_unadded[:15], "anilist_hits": anilist_hits[:6], "agent_turns": [], "final_match": match}
                        _persist_result(fid, rel_path, filename, match, row_status, row_source, trace_obj, dumped_ids)
                    else:
                        still.append((fid, rel_path, filename, path_ids, arr_hint, mi, candidates, id_verified, global_unadded, anilist_hits))
                unmatched = still

            if unmatched and audit.before_ai():
                still = []
                for u in unmatched:
                    try:
                        http_pool.shoko_req("GET", f"/api/v3/File/{u[0]}?include=AbsolutePaths", timeout=20)
                        known = u[4] or {}
                        gone = known.get("arr") in ("sonarr", "radarr") and known.get("arr_file_id") and not audit.arr_file_there(known["arr"], known["arr_file_id"])
                    except Exception:
                        gone = True
                    if not gone:
                        still.append(u)
                unmatched = still
            if not force_rescan_pending:
                unmatched, later = _share_out(unmatched, {i for i, st in existing.items() if st == "pending" and i not in stale_dups})
                if later or redo_left:
                    db.set_setting("pending_redo_left", json.dumps(later))
            imported_folders, ai_total = set(), len(unmatched)
            for idx, (fid, rel_path, filename, path_ids, arr_hint, mi, candidates, id_verified, global_unadded, anilist_hits) in enumerate(unmatched, 1):
                t0 = time.time()
                folder_key = parser.get_parent_folder(rel_path).lower()
                trace_turns, match = [], None
                if folder_key and folder_key in imported_folders:
                    candidates, id_verified, global_unadded, anilist_hits = gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=cache)
                    match, _ = try_deterministic_match(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
                    if _self_doubt(match, arr_hint, mi, rel_path, cache):
                        doubts[fid], match = _self_doubt(match, arr_hint, mi, rel_path, cache), None
                    if match is not None:
                        det_count += 1
                if match is None and _refresh_stale_anidb(arr_hint, id_verified, cache):
                    candidates, id_verified, global_unadded, anilist_hits = gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=cache)
                    match, _ = try_deterministic_match(arr_hint, id_verified, filename, mapping_idx, global_unadded, mi=mi, cache=cache)
                    if _self_doubt(match, arr_hint, mi, rel_path, cache):
                        doubts[fid], match = _self_doubt(match, arr_hint, mi, rel_path, cache), None
                    if match is not None:
                        det_count += 1
                known_bad = re.search(r"was removed from this episode before[^\]]*", str((arr_hint or {}).get("arr_warning") or ""))
                if match is None and known_bad:
                    # the guard has judged this very release and deletes it within the hour: 13 minutes of the AI for each of three
                    # Saint Seiya remake files held up that guard, the Hunter and everything else
                    match = {"series_id": None, "series_name": None, "episode_ids": [], "anidb_id": None, "range_start": None, "range_end": None, "episode_label": None,
                             "confidence": 0, "source": "Known wrong file", "meta_flag": "wrong_metadata", "reason": known_bad.group(0)[:400]}
                if match is None:
                    used_llm = True
                    ai_count += 1
                    config.set_state(stage="scan_ai", cur=idx, total=ai_total, sub=filename[:70], progress=f"[Pass 2/2 AI {idx}/{ai_total}] {filename[:55]}")
                    try:
                        if (doubts.get(fid) or {}).get("_alarms"):
                            arr_hint = dict(arr_hint, look_closely=doubts[fid]["_alarms"])
                        match, did_import = run_agent_match(fid, rel_path, filename, arr_hint, candidates, global_unadded, anilist_hits, mapping_idx, cache=cache, trace_turns=trace_turns)
                        if did_import and folder_key:
                            imported_folders.add(folder_key)
                    except Exception as ex:
                        if "out of memory" in str(ex).lower():
                            clients.unload_ollama()
                            time.sleep(60)
                        match = {"series_id": None, "series_name": None, "episode_ids": [], "anidb_id": None, "range_start": None, "range_end": None, "episode_label": None, "confidence": 0, "source": "AI Agent", "meta_flag": "", "reason": f"Agent error: {ex}"[:1000]}

                match = dict(match, _hint=arr_hint)
                if fid in doubts and match is not doubts[fid]:
                    match = _second_opinion(doubts[fid], match)
                match = _apply_undo_memory(fid, match)
                match["_file"] = filename
                row_status, row_source, did_auto = _maybe_auto_approve(fid, match, auto_tier1, used_eids_batch, cache)
                match.pop("_hint", None)
                if did_auto:
                    auto_linked += 1
                elapsed = round(time.time() - t0, 2)
                trace_obj = {"file_id": fid, "rel_path": rel_path, "elapsed_s": elapsed, "status": row_status, "path_ids": path_ids, "arr_hint": arr_hint, "id_verified": id_verified, "local_candidates": candidates, "global_unadded": global_unadded[:15], "anilist_hits": anilist_hits[:6], "agent_turns": trace_turns, "final_match": match}
                _persist_result(fid, rel_path, filename, match, row_status, row_source, trace_obj, dumped_ids)
                print(f"[RESULT #{fid}] {match['confidence']}% ({row_source}) [{row_status}] -> {match['series_name']} | {match['episode_label']} [{elapsed}s]")

            if used_llm:
                clients.unload_ollama()

        config.set_state(stage="audit_recent", cur=0, total=0, sub="Checking queues & recent imports...", progress="Running *Arr Queue & Shoko ED2K audit...")
        audit.run_arr_audit(full_library=False, arr_idx=arr_idx, cache=cache)

        summary = f"Up to date ({len(files)} unrecognized, 0 new) + *Arr audit complete" if total == 0 else f"Done: {total} analyzed ({det_count} det, {ai_count} AI, {auto_linked} auto-approved)" + (", GPU unloaded" if used_llm else "")
        cstats = cache.stats()
        with db.db_conn() as c:
            c.execute("INSERT INTO scan_runs (mode, total_files, det_count, ai_count, auto_linked, elapsed_s, cache_hits, cache_misses, stats_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      ("rescan_all" if force_rescan_pending else "incremental", total, det_count, ai_count, auto_linked, round(time.time() - scan_t0, 2), cstats["total_hits"], cstats["total_misses"], json.dumps(cstats)))
            c.execute("DELETE FROM scan_runs WHERE id NOT IN (SELECT id FROM scan_runs ORDER BY id DESC LIMIT 30)")
        config.set_state(progress=summary, last_run=time.strftime("%Y-%m-%d %H:%M:%S"))
        return True
    except Exception as e:
        telemetry.record_error("run_scan", e)
        config.diag_log("ERROR", f"run_scan: {e}")
        config.set_state(last_error=telemetry.redact(e), progress=telemetry.redact(f"Error: {e}"))
        if used_llm:
            clients.unload_ollama()
        return False
    finally:
        config.set_state(running=False, paused_vram=False, stage="", cur=0, total=0, sub="", op_started=0.0)
        config.scan_lock.release()
        with _wh_lock:
            rerun = _wh_state["queued"]
            _wh_state["queued"] = False
        if rerun:
            schedule_webhook_scan("queued-followup", delay_sec=15)


def scheduler_loop():
    time.sleep(8)
    while True:
        try:
            jobs.submit("scan", "Scheduled scan", run_scan, False)
            jobs.submit("rearm", "Re-arm missed re-downloads", audit.restore_missed_researches)
            from . import jf_seasons
            jobs.submit("jf_seasons", "Jellyfin seasons with another season's name", jf_seasons.run)
            if db.get_setting("auto_sort_groups", "false").lower() == "true":
                from . import groups as _groups
                # the AI review that Auto-Sort's 95%+ verdicts come from: once a day (cached cases cost nothing), then sort
                if time.time() - float(db.get_setting("groups_ai_last", "0") or 0) > 86400:
                    db.set_setting("groups_ai_last", str(int(time.time())))
                    jobs.submit("groups_ai", "AI review of Shoko groups", _groups.ai_review)
                jobs.submit("groups_auto", "Auto-sort Shoko groups", _groups.auto_sort)
            if db.get_setting("poster_auto", "true").lower() != "false":
                from . import posters as _posters
                jobs.submit("posters", "Find high-resolution posters (same artwork)", _posters.scan)
                from . import posterpick as _pick
                jobs.submit("poster_pick", "Best poster for every season and film", _pick.job)
            if db.get_setting("hunt_auto", "false").lower() == "true" and config.PROWLARR_URL:
                from . import hunter as _hunter
                jobs.submit("hunt", "Release Hunter: missing episodes & movies", _hunter.run)   # runs at most every 12 h
            if db.get_setting("specials_auto", "false").lower() == "true" and config.ANIME_SONARR_URL:
                from . import hunter as _hunter2
                jobs.submit("specials", "Monitor OVA/movie specials", _hunter2.monitor_specials)
            jobs.submit("guard_auto", "Arr Guard: automatic safe fixes", audit.auto_guard)
            if time.time() - float(db.get_setting("shifted_last", "0") or 0) > 7 * 86400 and config.ANIME_SONARR_URL:
                from . import shifted as _shifted
                db.set_setting("shifted_last", str(int(time.time())))
                jobs.submit("shifted", "Files one slot off in Sonarr", _shifted.run)
            from . import nsfw as _nsfw
            if _nsfw.has_new_shows():
                jobs.submit("nsfw", "18+ suggestions for newly added shows", _nsfw.scan)
            from . import tmdb_links as _tl, hunter as _h3
            jobs.submit("tmdb_links", "Link series missing a TMDB link", _tl.run)
            jobs.submit("dupes_xapp", "Remove Sonarr copies of Radarr films (same file)",
                        lambda: (True, f"Removed {_h3.resolve_cross_app_duplicates()} identical and "
                                       f"{sum(1 for _, v in _h3.resolve_film_duplicates() if v.startswith('Radarr keeps'))} lesser Sonarr copies of films Radarr has, "
                                       f"{sum(1 for _, v in _h3.resolve_series_duplicates() if v.endswith('keeps it'))} specials that their own series has, "
                                       f"{sum(1 for _, v in _h3.resolve_short_films() if v.startswith(('moves', 'deleted')))} films that were only an episode, "
                                       f"{len(_h3.fix_disc_quality())} film qualities corrected"))
            from . import adopt as _adopt
            jobs.submit("adopt_auto", "Adopt hand-added folders into Sonarr/Radarr (weekly)", _adopt.auto_adopt)
            jobs.submit("shoko_lost", "Files on disk that Shoko lost (daily)", _adopt.find_lost)
            from . import maintenance as _maint
            jobs.submit("maintenance", "Weekly maintenance (prune caches, compact database)", _maint.run)
        except Exception as ex:   # one bad cycle must never stop the scheduler
            telemetry.record_error("scheduler", ex)
            print(f"[WARN] Scheduler cycle failed: {ex}")
        time.sleep(max(300, int(config.SCAN_HOURS * 3600)))


def _seadex_summary():
    try:
        from . import seadex_upgrade
        return seadex_upgrade.summary()
    except Exception as ex:
        return {"error": str(ex)[:200]}


def _hunter_summary():
    try:
        from . import hunter
        last = json.loads(db.get_setting("hunt_last_report", "{}") or "{}")
        return {"enabled": bool(config.PROWLARR_URL), "auto": db.get_setting("hunt_auto", "false"),
                "last_run": last, "recent_items": hunter.recent(30), "seadex": _seadex_summary()}
    except Exception as ex:
        return {"error": str(ex)[:200]}


def build_debug_report(max_traces=15):
    max_traces = max(1, min(40, int(max_traces)))
    with db.db_conn() as c:
        by_status = dict(c.execute("SELECT status, count(*) FROM proposals GROUP BY status").fetchall())
        by_source = dict(c.execute("SELECT COALESCE(source,'?'), count(*) FROM proposals GROUP BY source").fetchall())
        by_flag = dict(c.execute("SELECT meta_flag, count(*) FROM proposals WHERE COALESCE(meta_flag,'') != '' GROUP BY meta_flag").fetchall())
        conf_buckets = {
            "95-100": c.execute("SELECT count(*) FROM proposals WHERE confidence >= 95").fetchone()[0],
            "70-94": c.execute("SELECT count(*) FROM proposals WHERE confidence BETWEEN 70 AND 94").fetchone()[0],
            "1-69": c.execute("SELECT count(*) FROM proposals WHERE confidence BETWEEN 1 AND 69").fetchone()[0],
            "0": c.execute("SELECT count(*) FROM proposals WHERE confidence = 0").fetchone()[0],
        }
        audit_tasks = []
        for r in c.execute("SELECT arr_type, title, action, confidence, status, summary, updated_at, payload_json FROM ai_tasks ORDER BY status, action, title").fetchall():
            t = dict(r)
            pj = t.pop("payload_json", None)
            if t["status"] == "proposed":
                try:
                    t["evidence"] = (json.loads(pj or "{}").get("evidence") or [])[:6]
                except Exception:
                    pass
            audit_tasks.append(t)
        scans = [dict(r) for r in c.execute("SELECT started_at, mode, total_files, det_count, ai_count, auto_linked, elapsed_s, cache_hits, cache_misses, stats_json FROM scan_runs ORDER BY id DESC LIMIT 15").fetchall()]
        for s in scans:
            try:
                s["cache"] = json.loads(s.pop("stats_json") or "{}")
            except Exception:
                s["cache"] = {}
        feedback = [dict(r) for r in c.execute("SELECT * FROM feedback_log ORDER BY id DESC LIMIT 25").fetchall()]
        overrides = [dict(r) for r in c.execute("SELECT * FROM overrides ORDER BY id DESC LIMIT 50").fetchall()]
        audit_counts = [dict(r) for r in c.execute("SELECT stage, status, severity, count(*) AS cnt FROM arr_audits GROUP BY stage, status, severity").fetchall()]
        audit_by_show = [dict(r) for r in c.execute("SELECT arr_type, stage, title, count(*) AS cnt, sum(CASE WHEN severity='blatant' THEN 1 ELSE 0 END) AS blatant, min(target_label) AS sample_target, min(reason) AS sample_reason FROM arr_audits WHERE status='open' GROUP BY arr_type, stage, title ORDER BY cnt DESC").fetchall()]
        audit_dismissed = [dict(r) for r in c.execute("SELECT stage, arr_type, severity, title, target_label, actual_label, reason, updated_at FROM arr_audits WHERE status='dismissed' ORDER BY updated_at DESC LIMIT 20").fetchall()]
        trace_rows = c.execute("SELECT t.file_id, t.trace_json, t.updated_at AS t_at, p.status AS p_status, p.confidence AS p_conf, p.meta_flag AS p_flag FROM traces t LEFT JOIN proposals p ON p.file_id=t.file_id ORDER BY t.updated_at DESC LIMIT 120").fetchall()

    det_times, ai_times, slowest, problem_traces = [], [], [], []
    ai_turns_sum, ai_ptok, ai_etok, ai_rejects, ai_files = 0, [], [], 0, 0
    for tr in trace_rows:
        try:
            obj = json.loads(tr["trace_json"])
        except Exception:
            continue
        el = float(obj.get("elapsed_s") or 0)
        turns, fm = obj.get("agent_turns") or [], obj.get("final_match") or {}
        if turns:
            ai_files += 1
            ai_times.append(el)
            ai_turns_sum += len(turns)
            for t in turns:
                if t.get("prompt_tokens"):
                    ai_ptok.append(t["prompt_tokens"])
                if t.get("eval_tokens"):
                    ai_etok.append(t["eval_tokens"])
                for cl in (t.get("calls") or []):
                    if "REJECTED:" in str(cl.get("result_preview") or ""):
                        ai_rejects += 1
        else:
            det_times.append(el)
        slowest.append({"file_id": obj.get("file_id"), "rel_path": obj.get("rel_path"), "elapsed_s": el, "source": fm.get("source"), "confidence": fm.get("confidence"), "turns": len(turns)})
        has_reject = any("REJECTED:" in str(cl.get("result_preview") or "") for t in turns for cl in (t.get("calls") or []))
        if ((tr["p_status"] == "pending" and (tr["p_conf"] or 0) < 95) or bool(tr["p_flag"]) or has_reject or (fm.get("confidence") or 0) < 85) and len(problem_traces) < max_traces:
            problem_traces.append({
                "file_id": obj.get("file_id"), "rel_path": obj.get("rel_path"), "elapsed_s": el, "traced_at": tr["t_at"],
                "status": tr["p_status"] or obj.get("status"), "arr_hint": obj.get("arr_hint"),
                "agent_turns": [{"turn": t.get("turn"), "ptok": t.get("prompt_tokens"), "etok": t.get("eval_tokens"), "calls": [{"fn": cl.get("fn"), "args": cl.get("args"), "res": str(cl.get("result_preview") or "")[:160]} for cl in (t.get("calls") or [])]} for t in turns],
                "final_match": fm,
            })

    slowest.sort(key=lambda x: x["elapsed_s"], reverse=True)
    rss_mb = None
    try:
        for ln in open("/proc/self/status", "r"):
            if ln.startswith("VmRSS:"):
                rss_mb = round(int(ln.split()[1]) / 1024.0, 1)
                break
    except Exception:
        pass
    db_mb = round(os.path.getsize(config.DB_PATH) / (1024 * 1024), 2) if os.path.exists(config.DB_PATH) else 0
    wal = config.DB_PATH + "-wal"
    table_rows = {}
    try:
        with db.db_conn() as c:
            for (tname,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
                table_rows[tname] = c.execute(f'SELECT count(*) FROM "{tname}"').fetchone()[0]
    except Exception as e:
        table_rows = {"error": str(e)[:120]}

    def _age_h(p):
        return round((time.time() - os.path.getmtime(p)) / 3600.0, 1) if os.path.exists(p) else None

    rep = {
        "report_version": 2,
        "system_health": {
            "process_rss_mb": rss_mb, "db_size_mb": db_mb,
            "gpu": clients.gpu_snapshot() or "nvidia-smi not available in the container",
            "db_wal_mb": round(os.path.getsize(wal) / (1024 * 1024), 2) if os.path.exists(wal) else 0,
            "db_table_rows": table_rows,
            "threads": threading.active_count(),
            "mounts": {mp: os.path.isdir(mp) for mp in ["/data"] + config.MEDIA_PATHS},
            "mapping_file_age_h": {"anibridge": _age_h(config.ANIBRIDGE_PATH), "anime_ids": _age_h(config.ANIME_IDS_PATH)},
        },
        "config": {
            "services_configured": {"sonarr": bool(config.ANIME_SONARR_URL and config.ANIME_SONARR_KEY), "radarr": bool(config.ANIME_RADARR_URL and config.ANIME_RADARR_KEY),
                                    "jellyfin_vram_yield": bool(config.JELLYFIN_URL and config.JELLYFIN_KEY), "searxng": bool(config.SEARXNG_URL),
                                    "bundled_ollama": config.OLLAMA_URL.startswith(("http://127.0.0.1", "http://localhost"))},
            "scan_interval_h": config.SCAN_HOURS, "webhook_delay_s": config.WEBHOOK_DELAY_SEC, "webhook_max_wait_s": config.WEBHOOK_MAX_WAIT_SEC,
            "pre_rescan_cooldown_h": config.PRE_RESCAN_COOLDOWN_HOURS, "auto_avdump": config.AUTO_AVDUMP,
            "force_ipv4": config.FORCE_IPV4, "media_paths": config.MEDIA_PATHS, "vram_pause_mb": config.VRAM_PAUSE_MB,
        },
        "jobs_queue": jobs.snapshot(),
        "telemetry": telemetry.snapshot(),
        "meta": {
            "version": config.VERSION, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": config.OLLAMA_MODEL, "vram_budget_mb": config.VRAM_PAUSE_MB,
            "anibridge_edges": mappings.MAPPINGS.anibridge_edges,
            "anime_ids_loaded": len(mappings.MAPPINGS.anidb_meta),
            "settings": {"ai_auto_sure": db.get_setting("ai_auto_sure", "false").lower() == "true", "auto_approve_tier1": db.get_setting("auto_approve_tier1", "true").lower() == "true", "auto_blocklist_arr": db.get_setting("auto_blocklist_arr", "false").lower() == "true"},
            "scan_state": config.get_state_snapshot(),
        },
        "proposal_summary": {"by_status": by_status, "by_source": by_source, "by_meta_flag": by_flag, "confidence_buckets": conf_buckets},
        "performance": {
            "det_files_traced": len(det_times), "det_avg_s": round(sum(det_times) / len(det_times), 2) if det_times else 0,
            "ai_files_traced": ai_files, "ai_avg_s": round(sum(ai_times) / len(ai_times), 2) if ai_times else 0,
            "ai_avg_turns": round(ai_turns_sum / ai_files, 2) if ai_files else 0,
            "ai_avg_prompt_tokens": round(sum(ai_ptok) / len(ai_ptok)) if ai_ptok else 0,
            "ai_avg_eval_tokens": round(sum(ai_etok) / len(ai_etok)) if ai_etok else 0,
            "ai_rejected_proposals": ai_rejects, "recent_scans": scans, "slowest_files": slowest[:10],
        },
        "overrides": overrides,
        "human_overrides": feedback,
        "arr_audit": {"counts": audit_counts, "by_show": audit_by_show, "dismissed_false_positives": audit_dismissed, "ai_tasks": audit_tasks},
        "suspect_links": _suspect_generic_links(),
        "anidb_corrections": _anidb_corrections(),
        "shoko_groups": _groups_summary(),
        "posters": _posters_summary(),
        "sonarr_api": {"v5_series_orders": len(clients.sonarr_series_orders()), "non_default_order_series": list(clients.sonarr_series_orders().items())[:20]},
        "fix_verification": _verify_result(),
        "release_hunter": _hunter_summary(),
        "problem_traces": problem_traces,
        "recent_events": config.get_diag_logs(80),
    }
    # Final safety net: no API key or token may leave the container in a report
    return json.loads(telemetry.redact(json.dumps(rep, default=str)))
