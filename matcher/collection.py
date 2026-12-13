"""Collection Planner: every part of every franchise you own, where it belongs, and what's missing.

How it works
  1. What you have: Shoko's series list (AniDB IDs + local/total episode counts).
  2. What exists:  AniList relations (sequels, prequels, side stories, summaries, films, OVAs) walked out
                   from every series you own, 50 entries per request, cached for 7 days.
  3. Where it goes: the anime-ids list (Kometa) gives each AniDB entry its TVDB show + season and its TMDB
                   movie; AniBridge gives exact TVDB special numbers. Rules:
                     - Film with its own TMDB movie            -> Radarr (theatrical release, movie-style names)
                     - TVDB season 0 (OVA/ONA/special/recap)   -> Sonarr specials (S00Exx)
                     - TVDB season N                           -> Sonarr season N
                     - Neither                                 -> not obtainable through Sonarr/Radarr
  4. Actions (always confirmed in the UI): add a film to Radarr, or monitor + search episodes in Sonarr
     (adding the series first when it isn't there), using the quality profile and root folder you
     already use most.
"""
import collections
import json
import os
import time

from . import clients, config, db, http_pool, mappings

ANILIST_URL = "https://graphql.anilist.co"
FOLLOW = {"SEQUEL", "PREQUEL", "SIDE_STORY", "SUMMARY", "PARENT"}      # same continuity: walk them all
ONE_HOP = {"ALTERNATIVE", "SPIN_OFF"}                                   # list them, don't walk further
MAX_NODES_PER_FRANCHISE = 80
CACHE_DAYS = 7
_QUERY = """query ($ids: [Int], $page: Int) { Page(page: $page, perPage: 50) { media(id_in: $ids, type: ANIME) {
  id format episodes status duration genres description(asHtml: false) startDate { year month day } title { romaji english }
  relations { edges { relationType node { id type format } } } } } }"""

_kometa = {"mtime": None, "by_aid": {}, "aid_by_anilist": {}}
_last = {"ran_at": None, "summary": None}


def last_result():
    return dict(_last)


# ---------------------------------------------------------------------------------------------- data
def _ensure_tables():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS anilist_cache (id INTEGER PRIMARY KEY, data_json TEXT NOT NULL, fetched_at INTEGER NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS collection_plan (franchise_key TEXT PRIMARY KEY, title TEXT, nodes_json TEXT NOT NULL, "
                  "have INTEGER DEFAULT 0, missing INTEGER DEFAULT 0, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")


def _kometa_index():
    """AniDB -> {tvdb_id, tvdb_season, tvdb_epoffset, tmdb_movie_id, tmdb_show_id, anilist_id} from anime_ids.json."""
    path = config.ANIME_IDS_PATH
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return _kometa
    if _kometa["mtime"] == mt:
        return _kometa
    by_aid, by_al = {}, collections.defaultdict(list)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    for k, e in data.items():
        if not k.isdigit() or not isinstance(e, dict):
            continue
        aid = int(k)
        def _int(v):
            try:
                return int(str(v).split(",")[0])
            except (TypeError, ValueError):
                return None
        rec = {"tvdb_id": _int(e.get("tvdb_id")), "tvdb_season": _int(e.get("tvdb_season")), "tvdb_epoffset": _int(e.get("tvdb_epoffset")) or 0,
               "tmdb_movie_id": _int(e.get("tmdb_movie_id")), "tmdb_show_id": _int(e.get("tmdb_show_id")), "anilist_id": _int(e.get("anilist_id"))}
        by_aid[aid] = rec
        if rec["anilist_id"]:
            by_al[rec["anilist_id"]].append(aid)
    _kometa.update(mtime=mt, by_aid=by_aid, aid_by_anilist=dict(by_al))
    return _kometa


def _shoko_series():
    """AniDB id -> {id, name, local, total} for every series in Shoko."""
    out = {}
    for s in shoko_list_all("/api/v3/Series"):
        ids = s.get("IDs") or {}
        aid = ids.get("AniDB")
        if not aid:
            continue
        sz = s.get("Sizes") or {}
        loc, tot = sz.get("Local") or {}, sz.get("Total") or {}
        out[int(aid)] = {"id": ids.get("ID"), "name": s.get("Name"), "top": int(ids.get("TopLevelGroup") or 0),
                         "local": int(loc.get("Episodes") or 0) + int(loc.get("Specials") or 0),
                         "local_eps": int(loc.get("Episodes") or 0), "total_eps": int(tot.get("Episodes") or 0)}
    return out


def shoko_list_all(path, extra="", page_cap=100):
    """Every item of a Shoko v3 list endpoint. pageSize=0 means 'all' in Shoko; the API caps pageSize
    at 100 (250 for some lists), so fall back to paging when a build doesn't honour 0."""
    sep = "&" if "?" in path else "?"
    res = http_pool.shoko_req("GET", f"{path}{sep}pageSize=0{extra}", timeout=120) or {}
    lst = res.get("List", []) if isinstance(res, dict) else (res or [])
    total = res.get("Total", len(lst)) if isinstance(res, dict) else len(lst)
    if len(lst) >= total:
        return lst
    out, page = [], 1
    while True:
        res = http_pool.shoko_req("GET", f"{path}{sep}pageSize={page_cap}&page={page}{extra}", timeout=60) or {}
        part = res.get("List", []) if isinstance(res, dict) else (res or [])
        out += part
        if len(part) < page_cap:
            return out
        page += 1


def _anilist_fetch(ids):
    """{anilist_id: media} for the ids, from the 7-day cache or AniList (50 per request, rate-limit aware)."""
    ids = [int(i) for i in ids if i]
    now, out, need = int(time.time()), {}, []
    with db.db_conn() as c:
        for i in ids:
            r = c.execute("SELECT data_json, fetched_at FROM anilist_cache WHERE id=?", (i,)).fetchone()
            if r and now - r["fetched_at"] < CACHE_DAYS * 86400:
                out[i] = json.loads(r["data_json"])
            else:
                need.append(i)
    for k in range(0, len(need), 50):
        chunk = need[k:k + 50]
        for attempt in range(4):
            try:
                res = http_pool.http_json("POST", ANILIST_URL, payload={"query": _QUERY, "variables": {"ids": chunk, "page": 1}}, timeout=30) or {}
                media = ((res.get("data") or {}).get("Page") or {}).get("media") or []
                with db.db_conn() as c:
                    for m in media:
                        out[int(m["id"])] = m
                        c.execute("INSERT OR REPLACE INTO anilist_cache (id, data_json, fetched_at) VALUES (?, ?, ?)", (int(m["id"]), json.dumps(m), now))
                break
            except Exception as ex:
                if "HTTP 429" in str(ex) or "Too Many" in str(ex):
                    time.sleep(61)   # AniList rate limit (30-90 req/min): wait out the window
                    continue
                print(f"[WARN] AniList batch failed: {str(ex)[:120]}")
                break
        time.sleep(2.1)   # stay under AniList's degraded limit of 30 requests/minute
    return out


# ------------------------------------------------------------------------------------------ placement
def _title(m):
    t = m.get("title") or {}
    return t.get("english") or t.get("romaji") or f"AniList #{m.get('id')}"


def _tvdb_slots(aid, k, n_eps):
    """['S00E05', ...] for an AniDB entry: AniBridge episode links first, else the anime-ids season + offset."""
    slots = []
    for n in range(1, min(int(n_eps or 1), 60) + 1):
        try:
            for _, s, eps in mappings.MAPPINGS.resolve_anidb_to_tvdb(aid, "Episode", n, tvdb_id=k.get("tvdb_id")):
                slots += [f"S{int(s):02d}E{int(e):02d}" for e in eps]
        except Exception:
            pass
    if not slots and k.get("tvdb_season") is not None and k["tvdb_season"] >= 0 and n_eps:
        slots = [f"S{k['tvdb_season']:02d}E{k['tvdb_epoffset'] + n:02d}" for n in range(1, min(int(n_eps), 60) + 1)]
    return list(dict.fromkeys(slots))


def place(fmt, k, aid, n_eps):
    """Where an entry belongs: (target, detail, why)."""
    k = k or {}
    tvdb, season, tmdb_movie = k.get("tvdb_id"), k.get("tvdb_season"), k.get("tmdb_movie_id")
    if fmt == "MOVIE":
        if tmdb_movie:
            return "radarr", {"tmdb_id": tmdb_movie}, "Film with its own TMDB movie: Radarr finds movie-style releases and keeps it out of the series"
        if tvdb is not None and season == 0:
            return "sonarr", {"tvdb_id": tvdb, "slots": _tvdb_slots(aid, k, 1)}, "No TMDB movie, but TVDB lists it as a special: Sonarr S00"
        if tvdb:
            return "sonarr", {"tvdb_id": tvdb, "season": season, "slots": _tvdb_slots(aid, k, 1)}, "No TMDB movie; TVDB has it inside the series"
        return "none", {}, "Neither TVDB nor TMDB has it: Sonarr/Radarr can't fetch it (grab by hand)"
    if tvdb is not None and season == 0:
        return "sonarr", {"tvdb_id": tvdb, "slots": _tvdb_slots(aid, k, n_eps)}, "TVDB lists it as specials: Sonarr S00"
    if tvdb:
        return "sonarr", {"tvdb_id": tvdb, "season": season, "slots": _tvdb_slots(aid, k, n_eps)}, \
            ("Whole show on TVDB: Sonarr" if season in (None, -1) else f"TVDB season {season}: Sonarr")
    if tmdb_movie:
        return "radarr", {"tmdb_id": tmdb_movie}, "Not on TVDB but TMDB has it as a movie: Radarr"
    return "none", {}, "Neither TVDB nor TMDB has it: Sonarr/Radarr can't fetch it (grab by hand)"


# ----------------------------------------------------------------------------------------------- plan
def build_plan():
    t0 = time.time()
    _ensure_tables()
    mappings.MAPPINGS.refresh_if_needed()
    kom = _kometa_index()
    config.set_state(progress="Collection Planner: reading Shoko series...")
    owned = _shoko_series()
    seeds = {kom["by_aid"].get(aid, {}).get("anilist_id") for aid in owned}
    seeds = {s for s in seeds if s}

    nodes, rel_from, frontier, hop1 = {}, {}, set(seeds), set()
    for s in seeds:
        rel_from[s] = "OWNED"
    depth = 0
    while frontier and depth < 12:
        depth += 1
        config.set_state(progress=f"Collection Planner: AniList relations, wave {depth} ({len(frontier)} entries)...")
        got = _anilist_fetch(sorted(frontier))
        nodes.update(got)
        nxt = set()
        for mid in frontier:
            m = got.get(mid)
            if not m or mid in hop1:
                continue
            for e in ((m.get("relations") or {}).get("edges") or []):
                nd, rt = e.get("node") or {}, e.get("relationType")
                if nd.get("type") != "ANIME" or not nd.get("id"):
                    continue
                nid = int(nd["id"])
                if nid in nodes or nid in nxt or nid in frontier:
                    continue
                if rt in FOLLOW:
                    nxt.add(nid)
                    rel_from.setdefault(nid, rt)
                elif rt in ONE_HOP:
                    nxt.add(nid)
                    hop1.add(nid)
                    rel_from.setdefault(nid, rt)
        frontier = nxt

    # Franchises: connected components over continuity edges (one-hop extras attach to their neighbour)
    parent = {}
    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for mid, m in nodes.items():
        find(mid)
        for e in ((m.get("relations") or {}).get("edges") or []):
            nid = int((e.get("node") or {}).get("id") or 0)
            if nid in nodes and (e.get("relationType") in FOLLOW or nid in hop1 or mid in hop1):
                parent[find(mid)] = find(nid)
    groups = collections.defaultdict(list)
    for mid in nodes:
        groups[find(mid)].append(mid)

    # Your Shoko collections (top-level groups = what Shokofin shows in Jellyfin)
    gnames = {}
    try:
        for g in shoko_list_all("/api/v3/Group", "&topLevelOnly=true&includeEmpty=false"):
            gid = (g.get("IDs") or {}).get("ID")
            if gid:
                gnames[int(gid)] = g.get("Name")
    except Exception as ex:
        print(f"[WARN] Collection Planner: Shoko groups unavailable ({str(ex)[:80]}); franchises not split by collection")

    radarr = {int(m["tmdbId"]): m for m in clients.radarr_movie_list() if m.get("tmdbId")} if config.ANIME_RADARR_URL else {}
    sonarr = {int(s["tvdbId"]): s for s in clients.sonarr_series_list() if s.get("tvdbId")} if config.ANIME_SONARR_URL else {}
    rows, tot_missing = [], 0
    for root, members in groups.items():
        if not any(m in seeds for m in members):
            continue
        members = sorted(members, key=lambda i: ((nodes[i].get("startDate") or {}).get("year") or 9999, (nodes[i].get("startDate") or {}).get("month") or 13, i))[:MAX_NODES_PER_FRANCHISE]
        items = []
        for mid in members:
            m = nodes[mid]
            aids = kom["aid_by_anilist"].get(mid, [])
            aid = aids[0] if aids else None
            k = kom["by_aid"].get(aid) if aid else None
            have = next((owned[a] for a in aids if a in owned), None)
            fmt = m.get("format") or "?"
            target, detail, why = place(fmt, k, aid, m.get("episodes"))
            if m.get("status") == "NOT_YET_RELEASED":
                status = "upcoming"
            elif have and have["local"] > 0:
                status = "complete" if (not have["total_eps"] or have["local_eps"] >= have["total_eps"]) else "partial"
            elif have:
                status = "in_shoko_no_files"
            else:
                status = "missing"
            tracked = None
            if target == "radarr":
                mv = radarr.get(detail.get("tmdb_id"))
                tracked = None if not mv else ("has file" if mv.get("hasFile") else ("monitored" if mv.get("monitored") else "unmonitored"))
            elif target == "sonarr":
                tracked = "series in Sonarr" if sonarr.get(detail.get("tvdb_id")) else None
            if status == "missing" and tracked == "has file":
                status = "arr_unmatched"   # Radarr has it; Shoko just hasn't matched the file yet
            if status in ("missing", "partial"):
                tot_missing += 1
            items.append({"anilist_id": mid, "anidb_id": aid, "title": _title(m), "format": fmt, "episodes": m.get("episodes"),
                          "year": (m.get("startDate") or {}).get("year"), "relation": rel_from.get(mid, "RELATED"),
                          "status": status, "have": f"{have['local_eps']}/{have['total_eps']}" if have else None,
                          "target": target, "detail": detail, "why": why, "tracked": tracked, "music": fmt == "MUSIC"})
        _assign_collections(items, nodes, owned, kom, gnames)
        franchise = next((i for i in items if i["format"] in ("TV", "TV_SHORT")), items[0])["title"]
        parts = collections.OrderedDict()
        for i in items:
            parts.setdefault(i.get("collection_id") or 0, []).append(i)
        if len(parts) > 1 and 0 in parts:   # unplaced entries ride with the biggest collection
            rest = parts.pop(0)
            max(parts.values(), key=len).extend(rest)
        for cid, its in parts.items():
            title = gnames.get(cid) or franchise
            if len(parts) > 1:
                title += f"  (part of {franchise})" if title != franchise else ""
            n_have = sum(1 for i in its if i["status"] in ("complete", "partial"))
            n_miss = sum(1 for i in its if i["status"] in ("missing", "partial") and not i["music"])
            rows.append((f"al:{min(members)}" + (f":g{cid}" if len(parts) > 1 else ""), title, json.dumps(its, ensure_ascii=False), n_have, n_miss))

    with db.db_conn() as c:
        c.execute("DELETE FROM collection_plan")
        c.executemany("INSERT INTO collection_plan (franchise_key, title, nodes_json, have, missing) VALUES (?, ?, ?, ?, ?)", rows)
    gaps = sum(1 for r in rows if r[4] > 0)
    n_fr = len({r[0].split(":g")[0] for r in rows})
    summary = f"Collection Planner: {n_fr} franchise(s) in {len(rows)} collection row(s), {gaps} with gaps ({sum(r[4] for r in rows)} missing or partial entries) in {round(time.time() - t0)}s"
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary)
    config.diag_log("COLLECTION", summary)
    config.set_state(progress=summary)
    return True, summary


def _assign_collections(items, nodes, owned, kom, gnames):
    """Which of your Shoko collections each entry belongs to: owned entries where they are now,
    missing ones join the collection of their nearest owned relative (AniList relation hops), so a franchise
    you split on purpose (Gundam UC vs Cosmic Era) is counted per collection."""
    ids = {i["anilist_id"] for i in items}
    adj = collections.defaultdict(set)
    for mid in ids:
        for e in ((nodes.get(mid) or {}).get("relations") or {}).get("edges") or []:
            nid = int((e.get("node") or {}).get("id") or 0)
            if nid in ids:
                adj[mid].add(nid)
                adj[nid].add(mid)
    def fam(fmt):
        return "movie" if fmt == "MOVIE" else ("series" if fmt in ("TV", "TV_SHORT", "ONA") else "extra")
    where, dist, fams = {}, {}, collections.defaultdict(set)
    for i in items:
        tops = [owned[a]["top"] for a in kom["aid_by_anilist"].get(i["anilist_id"], []) if a in owned and owned[a].get("top")]
        if tops:
            where[i["anilist_id"]] = tops[0]
            fams[tops[0]].add(fam(i["format"]))
    for cid in set(where.values()):   # hop distance from each collection's owned entries
        d = {x: 0 for x, c in where.items() if c == cid}
        queue = list(d)
        while queue:
            nxt = []
            for x in queue:
                for y in adj[x]:
                    if y not in d:
                        d[y] = d[x] + 1
                        nxt.append(y)
            queue = nxt
        dist[cid] = d
    for i in items:
        mid = i["anilist_id"]
        if mid in where:
            continue
        reach = {cid: d[mid] for cid, d in dist.items() if mid in d}
        if reach:
            # a missing season joins the collection that holds your seasons, a missing film the one with your films;
            # otherwise the nearest owned relative wins
            same = {c: v for c, v in reach.items() if fam(i["format"]) != "extra" and fam(i["format"]) in fams[c]}
            pool = same or reach
            where[mid] = min(pool, key=lambda c: (pool[c], c))
    for i in items:
        cid = where.get(i["anilist_id"])
        i["collection_id"] = cid or 0
        i["collection"] = gnames.get(cid) if cid else None


def plan_rows(only_gaps=True, limit=400):
    _ensure_tables()
    with db.db_conn() as c:
        q = "SELECT franchise_key, title, nodes_json, have, missing, updated_at FROM collection_plan " + ("WHERE missing > 0 " if only_gaps else "") + "ORDER BY missing DESC, title LIMIT ?"
        return [dict(r, nodes=json.loads(r["nodes_json"])) for r in c.execute(q, (int(limit),))]


# -------------------------------------------------------------------------------------------- actions
def _most_used(items, key):
    cnt = collections.Counter(x.get(key) for x in items if x.get(key) is not None)
    return cnt.most_common(1)[0][0] if cnt else None


def _root_of(items):
    cnt = collections.Counter(os.path.dirname((x.get("path") or "").rstrip("/")) for x in items if x.get("path"))
    return cnt.most_common(1)[0][0] if cnt else None


def add_to_radarr(tmdb_id):
    tmdb_id = int(tmdb_id)
    movies = clients.radarr_movie_list()
    if any(int(m.get("tmdbId") or 0) == tmdb_id for m in movies):
        return False, "Already in Radarr"
    look = http_pool.arr_req("radarr", "GET", f"/api/v3/movie/lookup/tmdb?tmdbId={tmdb_id}", timeout=20) or {}
    if not look.get("title"):
        return False, f"Radarr couldn't find TMDB #{tmdb_id}"
    prof, root = _most_used(movies, "qualityProfileId"), _root_of(movies)
    if not prof or not root:
        rf = http_pool.arr_req("radarr", "GET", "/api/v3/rootfolder", timeout=15) or []
        qp = http_pool.arr_req("radarr", "GET", "/api/v3/qualityprofile", timeout=15) or []
        root = root or (rf[0]["path"] if rf else None)
        prof = prof or (qp[0]["id"] if qp else None)
    body = dict(look, qualityProfileId=prof, rootFolderPath=root, monitored=True, minimumAvailability="released",
                addOptions={"searchForMovie": True})
    http_pool.arr_req("radarr", "POST", "/api/v3/movie", payload=body, timeout=30)
    clients.invalidate_arr_lists()
    msg = f"Added '{look.get('title')} ({look.get('year')})' to Radarr in {root} and started a search"
    config.diag_log("COLLECTION", msg)
    return True, msg


def monitor_in_sonarr(tvdb_id, slots):
    """Monitor + search the given SxxEyy slots; add the series (unmonitored) first if Sonarr doesn't have it."""
    tvdb_id, slots = int(tvdb_id), [s for s in (slots or []) if s]
    if not slots:
        return False, "No TVDB episodes are mapped for this entry; add it by hand"
    series = clients.sonarr_series_list()
    s = next((x for x in series if int(x.get("tvdbId") or 0) == tvdb_id), None)
    added = ""
    if not s:
        look = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/lookup?term=tvdb:{tvdb_id}", timeout=20) or []
        if not look:
            return False, f"Sonarr couldn't find TVDB #{tvdb_id}"
        body = dict(look[0], qualityProfileId=_most_used(series, "qualityProfileId"), rootFolderPath=_root_of(series),
                    seriesType="anime", seasonFolder=True, monitored=True,
                    addOptions={"monitor": "none", "searchForMissingEpisodes": False})
        s = http_pool.arr_req("sonarr", "POST", "/api/v3/series", payload=body, timeout=30) or {}
        clients.invalidate_arr_lists()
        added = f"Added '{s.get('title')}' to Sonarr (nothing else monitored). "
        time.sleep(3)   # let Sonarr pull the episode list
    eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=20) or []
    want = {(int(x[1:3]), int(x[4:])) for x in slots}
    ids = [int(e["id"]) for e in eps if (int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)) in want and not e.get("hasFile")]
    if not ids:
        return True, added + "Those episodes already have files (or Sonarr doesn't list them yet)"
    http_pool.arr_req("sonarr", "PUT", "/api/v3/episode/monitor", payload={"episodeIds": ids, "monitored": True}, timeout=15)
    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": ids}, timeout=15)
    msg = added + f"Monitored and searched {len(ids)} episode(s) of '{s.get('title')}': {', '.join(sorted(slots)[:6])}{'...' if len(slots) > 6 else ''}"
    config.diag_log("COLLECTION", msg)
    return True, msg
