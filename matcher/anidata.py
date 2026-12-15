"""Shared lookups for the Shoko Groups doctor: Shoko list paging, the Kometa anime-ids index
(AniDB -> TVDB/TMDB/AniList) and AniList media (relations, blurb, genres) with a 7-day cache."""
import collections
import json
import os
import time

from . import config, db, http_pool

ANILIST_URL = "https://graphql.anilist.co"
CACHE_DAYS = 7
_QUERY = """query ($ids: [Int], $page: Int) { Page(page: $page, perPage: 50) { media(id_in: $ids, type: ANIME) {
  id idMal format episodes status genres description(asHtml: false) startDate { year month day } title { romaji english }
  coverImage { extraLarge large }
  relations { edges { relationType node { id type format startDate { year } title { romaji english } } } } } } }"""
_SCHEMA = 4   # bump when _QUERY gains fields: older cache entries are refetched

_kometa = {"mtime": None, "by_aid": {}, "aid_by_anilist": {}}


def kometa_index():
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


def anilist_fetch(ids):
    """{anilist_id: media} for the ids, from the 7-day cache or AniList (50 per request, rate-limit aware)."""
    ids = [int(i) for i in ids if i]
    now, out, need = int(time.time()), {}, []
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS anilist_cache (id INTEGER PRIMARY KEY, data_json TEXT NOT NULL, fetched_at INTEGER NOT NULL)")
        rows = {}
        for k in range(0, len(ids), 500):   # one query per 500 ids instead of one per id
            part = ids[k:k + 500]
            for r in c.execute(f"SELECT id, data_json, fetched_at FROM anilist_cache WHERE id IN ({','.join('?' * len(part))})", part):
                rows[r["id"]] = r
        for i in dict.fromkeys(ids):
            r = rows.get(i)
            m = json.loads(r["data_json"]) if r and now - r["fetched_at"] < CACHE_DAYS * 86400 else None
            if m and m.get("_v") == _SCHEMA:
                out[i] = m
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
                        m["_v"] = _SCHEMA
                        out[int(m["id"])] = m
                        c.execute("INSERT OR REPLACE INTO anilist_cache (id, data_json, fetched_at) VALUES (?, ?, ?)", (int(m["id"]), json.dumps(m), now))
                break
            except Exception as ex:
                if "HTTP 429" in str(ex) or "Too Many" in str(ex):
                    time.sleep(61)   # AniList rate limit (30-90 req/min): wait out the window
                    continue
                print(f"[WARN] AniList batch failed: {str(ex)[:120]}")
                break
        if k + 50 < len(need):
            time.sleep(2.1)   # stay under AniList's degraded limit of 30 requests/minute
    return out


def anilist_related(m, limit=14):
    """AniList relations of one entry as readable lines, titles included (also for entries you don't own)."""
    out = []
    for e in ((m.get("relations") or {}).get("edges") or []):
        nd = e.get("node") or {}
        if nd.get("type") not in (None, "ANIME"):
            continue
        out.append(f"{e.get('relationType')}: {anilist_title(nd)} ({nd.get('format') or '?'}, {(nd.get('startDate') or {}).get('year') or '?'})")
    return out[:limit]


def anilist_title(m):
    t = m.get("title") or {}
    return t.get("english") or t.get("romaji") or f"AniList #{m.get('id')}"
