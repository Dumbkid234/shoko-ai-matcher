"""Adopt hand-added folders into Sonarr/Radarr.

A pack dropped straight into the library (e.g. '[hchcsen] Mobile Suit Gundam SEED S01 [...]') plays fine through
Shoko but Sonarr/Radarr don't know it: no upgrades, no Release Hunter, no Arr Guard. Adopting it uses what Shoko
already proved by hash:
  - a file whose AniDB entry is a Movie with one TMDB movie id goes to Radarr (the movie is added first if needed,
    without searching). If Radarr already has that film with a file, the pack copy is a duplicate: it is reported, and
    deleted only when asked (delete_dupes) and Radarr's copy is at least as good (resolution, size).
  - every other file goes to the TVDB slot the mapping lists give its AniDB episode; the Sonarr series is added first if
    needed (your anime profile and root folder, monitored, no search).
  - files are MOVED (one import command per series or movie per folder), never copied; anything without a certain slot,
    or whose slot already has a file, stays where it is and is listed.
"""
import collections
import os
import shutil
import urllib.parse

from . import config, http_pool, mappings

_VIDEO = (".mkv", ".mp4", ".avi", ".m2ts", ".ts", ".webm", ".mov", ".wmv", ".ogm")


def _media_owner(*paths):
    """Folders this app creates belong to the media user (Unraid nobody:users), like everything else in the library,
    so Sonarr/Radarr can move files in and out of them."""
    for p in paths:
        try:
            os.chown(p, int(os.environ.get("PUID", 99)), int(os.environ.get("PGID", 100)))
        except Exception:
            pass


def _shoko_index():
    """Every Shoko file by its top folder, read once (42k files) and kept for half an hour."""
    def _build():
        idx, page = collections.defaultdict(list), 1
        while True:
            d = http_pool.shoko_req("GET", f"/api/v3/File?pageSize=1000&page={page}&include=XRefs&include=MediaInfo", timeout=180) or {}
            rows = d.get("List") or []
            for f in rows:
                for loc in f.get("Locations") or []:
                    rp = (loc.get("RelativePath") or "").strip("/")
                    idx[rp.split("/", 1)[0]].append((rp, f))
            if len(rows) < 1000:
                break
            page += 1
        return idx
    return config.ttl_cached("adopt_shoko_index", 1800, _build)


def _shoko_files(folder):
    return _shoko_index().get(folder) or []


def _ep_info(eid):
    def _get():
        a = (http_pool.shoko_req("GET", f"/api/v3/Episode/{int(eid)}?includeDataFrom=AniDB", timeout=30) or {}).get("AniDB") or {}
        return {"Normal": "Episode", "Episode": "Episode", "Special": "Special"}.get(a.get("Type"), a.get("Type")), a.get("EpisodeNumber")
    return config.ttl_cached(f"adopt_ep_{int(eid)}", 86400, _get)


def _anidb_type(aid):
    return config.ttl_cached(f"adopt_type_{aid}", 86400,
                             lambda: (http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}", timeout=30) or {}).get("Type") or "")


def _tmdb_movie(aid):
    hits = set()
    for k, v in mappings.MAPPINGS.by_tmdb_movie.items():
        if int(aid) in {int(a) for a in (v if isinstance(v, (set, list, tuple)) else [v])}:
            hits.add(int(k))
    return next(iter(hits)) if len(hits) == 1 else None


def _most(items, key):
    c = collections.Counter(i.get(key) for i in items if i.get(key) is not None)
    return c.most_common(1)[0][0] if c else None


def _sonarr_series(tvdb, sonarr_all, profile_id=None, dry=False):
    s = next((x for x in sonarr_all if int(x.get("tvdbId") or 0) == int(tvdb)), None)
    if s or dry:
        return s
    lk = (http_pool.arr_req("sonarr", "GET", f"/api/v3/series/lookup?term=tvdb:{int(tvdb)}", timeout=60) or [None])[0]
    if not lk:
        return None
    body = dict(lk, qualityProfileId=profile_id or _most(sonarr_all, "qualityProfileId"), rootFolderPath=_most(
        [{"r": x["path"].rsplit("/", 1)[0]} for x in sonarr_all], "r"), seriesType=_most(sonarr_all, "seriesType") or "anime",
        monitored=True, seasonFolder=True, addOptions={"monitor": "all", "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False})
    body.pop("id", None)
    s = http_pool.arr_req("sonarr", "POST", "/api/v3/series", payload=body, timeout=120)
    sonarr_all.append(s)
    config.diag_log("ADOPT", f"Added '{s.get('title')}' (TVDB {tvdb}) to Sonarr")
    return s


def _radarr_movie(tmdb, radarr_all, dry=False):
    m = next((x for x in radarr_all if int(x.get("tmdbId") or 0) == int(tmdb)), None)
    if m or dry:
        return m
    lk = http_pool.arr_req("radarr", "GET", f"/api/v3/movie/lookup/tmdb?tmdbId={int(tmdb)}", timeout=60) or {}
    if not lk:
        return None
    body = dict(lk, qualityProfileId=_most(radarr_all, "qualityProfileId"), rootFolderPath=_most(radarr_all, "rootFolderPath"),
                monitored=True, minimumAvailability="released", addOptions={"searchForMovie": False})
    body.pop("id", None)
    m = http_pool.arr_req("radarr", "POST", "/api/v3/movie", payload=body, timeout=120)
    radarr_all.append(m)
    config.diag_log("ADOPT", f"Added '{m.get('title')}' (TMDB {tmdb}) to Radarr")
    return m


def adopt_folder(folder, dry=True, delete_dupes=False, sonarr_profile=None, only_tvdb=None):
    """-> report dict. folder: the top folder name inside the library (as Shoko's relative path has it)."""
    mappings.MAPPINGS.refresh_if_needed()
    sonarr_all = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=120) or []
    radarr_all = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=120) or []
    rep = {"folder": folder, "episodes": 0, "movies": 0, "dupes": [], "deleted": [], "left": [], "added": []}
    ep_plan = collections.defaultdict(list)    # series_id -> [(path, [episode ids])]
    mv_plan = {}                                # movie_id -> path
    slots_cache, used = {}, set()
    for rp, f in _shoko_files(folder):
        name = rp.rsplit("/", 1)[-1]
        if not name.lower().endswith(_VIDEO) or not os.path.exists(os.path.join("/anime", rp)):
            continue   # not a video, or already moved/deleted (Shoko's list can lag behind)
        refs = [(x["SeriesID"].get("AniDB"), e["ID"]) for x in f.get("SeriesIDs") or [] for e in x.get("EpisodeIDs") or []]
        aids = {a for a, _ in refs if a}
        if not refs or len(aids) != 1:
            rep["left"].append((name, "not identified by Shoko" if not refs else "spans several AniDB entries"))
            continue
        aid = next(iter(aids))
        if _anidb_type(aid) == "Movie" and len(refs) == 1 and _tmdb_movie(aid):
            tmdb = _tmdb_movie(aid)
            m = _radarr_movie(tmdb, radarr_all, dry)
            if m and m.get("hasFile"):
                mf = m.get("movieFile") or {}
                ours = int(f.get("Size") or 0)
                r_res = int(((mf.get("quality") or {}).get("quality") or {}).get("resolution") or 0)
                p_res = int(str(f.get("Resolution") or "0").rstrip("pi") or 0) if str(f.get("Resolution") or "").rstrip("pi").isdigit() else 0
                better = r_res >= p_res and int(mf.get("size") or 0) >= ours
                rep["dupes"].append((name, m.get("title"), "Radarr's copy is at least as good" if better else "the pack's copy may be better"))
                if delete_dupes and better and not dry:
                    os.remove(os.path.join("/anime", rp))
                    rep["deleted"].append(name)
                continue
            if not m:
                rep["added"].append(f"Radarr: TMDB {tmdb}")
                continue
            if m["id"] in mv_plan:
                rep["left"].append((name, "a second file for the same film"))
                continue
            mv_plan[m["id"]] = os.path.join("/anime", rp)
            continue
        slots = set()
        for a, eid in refs:
            t, n = _ep_info(eid)
            for tv, ss, ee in mappings.MAPPINGS.resolve_anidb_to_tvdb(a, t, n):
                slots |= {(tv, ss, e1) for e1 in ee}
        tvdbs = {s[0] for s in slots}
        if not slots or len(tvdbs) != 1 or (only_tvdb and next(iter(tvdbs)) != int(only_tvdb)):
            rep["left"].append((name, "no TVDB slot in the mapping lists" if not slots else "maps to several TVDB shows"))
            continue
        tvdb = next(iter(tvdbs))
        s = _sonarr_series(tvdb, sonarr_all, sonarr_profile, dry)
        if not s:
            if dry:
                rep["added"].append(f"Sonarr: TVDB {tvdb}")
                ep_plan[f"new:{tvdb}"].append((name, sorted(slots)))
            else:
                rep["left"].append((name, f"TVDB {tvdb} not found in Sonarr's lookup"))
            continue
        if s["id"] not in slots_cache:
            eps_all = []
            for _ in range(12):   # a series Sonarr just added gets its episode list a few seconds later
                eps_all = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=120) or []
                if eps_all:
                    break
                import time as _t
                _t.sleep(10)
            slots_cache[s["id"]] = {(int(e["seasonNumber"]), int(e["episodeNumber"])): e for e in eps_all}
        eps = [slots_cache[s["id"]].get((ss, e1)) for _, ss, e1 in sorted(slots)]
        keys = {(s["id"], ss, e1) for _, ss, e1 in slots}
        if not all(eps) or any(e.get("hasFile") for e in eps) or keys & used:
            rep["left"].append((name, "slot already has a file" if all(eps) else "slot not in Sonarr yet"))
            continue
        used |= keys
        ep_plan[s["id"]].append((os.path.join("/anime", rp), [e["id"] for e in eps]))
    if not dry:
        # Sonarr/Radarr run as the media user: a root-owned pack folder would make every move fail with 'Permission denied'
        top = os.path.join("/anime", folder)
        for dirpath, dirnames, filenames in os.walk(top):
            _media_owner(dirpath, *[os.path.join(dirpath, f) for f in filenames])
    if dry:
        rep["episodes"] = sum(len(v) for v in ep_plan.values())
        rep["movies"] = len(mv_plan)
        rep["added"] = sorted(set(rep["added"]))
        return rep
    # imports: Sonarr reads each file once more for quality/languages; one ManualImport per series
    # Sonarr reads the folder ONCE, before anything moves (a second read would trip over files already moved)
    items = {}
    if ep_plan:
        try:
            items = {i["path"]: i for i in http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?folder={urllib.parse.quote('/anime/' + folder)}"
                                                           "&filterExistingFiles=false", timeout=600) or []}
        except Exception as ex:
            print(f"[WARN] Adopt: Sonarr couldn't read '{folder}' ({str(ex)[:120]}); importing with default quality")
    for sid, files in ep_plan.items():
        body = []
        for path, ep_ids in files:
            it = items.get(path) or {}
            q = it.get("quality") if ((it.get("quality") or {}).get("quality") or {}).get("id") else \
                {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1, "real": 0}}
            if not os.path.exists(path):
                continue
            body.append({"path": path, "seriesId": int(sid), "episodeIds": ep_ids, "quality": q, "languages": it.get("languages") or [],
                         "releaseGroup": it.get("releaseGroup") or "", "indexerFlags": 0})
        if body:
            http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "ManualImport", "importMode": "move", "files": body}, timeout=120)
            rep["episodes"] += len(body)
    if mv_plan:
        # Radarr can't see the anime share: stage the films inside its own share first (same names), then import from there
        roots = [r.get("path") for r in http_pool.arr_req("radarr", "GET", "/api/v3/rootfolder", timeout=30) or [] if r.get("path")]
        stage = os.path.join(roots[0] if roots else "/Anime Movies", "_adopt", folder)
        os.makedirs(stage, exist_ok=True)
        _media_owner(os.path.dirname(stage), stage)
        for mid in list(mv_plan):
            dst = os.path.join(stage, os.path.basename(mv_plan[mid]))
            shutil.move(mv_plan[mid], dst)
            mv_plan[mid] = dst
        items = {i["path"]: i for i in http_pool.arr_req("radarr", "GET", f"/api/v3/manualimport?folder={urllib.parse.quote(stage)}"
                                                       "&filterExistingFiles=false", timeout=180) or []}
        body = []
        for mid, path in mv_plan.items():
            it = items.get(path) or {}
            q = it.get("quality") if ((it.get("quality") or {}).get("quality") or {}).get("id") else \
                {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1, "real": 0}}
            body.append({"path": path, "movieId": int(mid), "quality": q, "languages": it.get("languages") or [],
                         "releaseGroup": it.get("releaseGroup") or "", "indexerFlags": 0})
        http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={"name": "ManualImport", "importMode": "move", "files": body}, timeout=120)
        rep["movies"] = len(body)
    config.diag_log("ADOPT", f"'{folder}': {rep['episodes']} episode file(s) to Sonarr, {rep['movies']} film(s) to Radarr, "
                             f"{len(rep['deleted'])} duplicate film copy/copies deleted, {len(rep['left'])} left in place")
    return rep


AUTO_PER_RUN = 5


def unmanaged_folders():
    """Top-level library folders Sonarr/Radarr don't know (hand-added packs)."""
    son = {x["path"].rstrip("/").rsplit("/", 1)[-1] for x in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=120) or []}
    try:
        names = os.listdir("/anime")
    except Exception:
        return []
    return sorted(d for d in names if os.path.isdir(os.path.join("/anime", d)) and d not in son and not d.startswith((".", "_"))
                  and "[tvdb-" not in d and "[imdbid-" not in d)


def auto_adopt():
    """Weekly: adopt new hand-added folders, but only those where EVERY video file has a certain place (nothing would be
    left behind); files are moved, never deleted. Others are listed for you. -> (ok, message)"""
    from . import db
    import time as _t
    if db.get_setting("adopt_auto", "true").lower() != "true":
        return True, "Auto-adopt is off"
    now = int(_t.time())
    if now - int(db.get_setting("adopt_last", "0") or 0) < 7 * 86400:
        return True, "Auto-adopt ran this week"
    db.set_setting("adopt_last", str(now))
    done, waiting = [], []
    for fo in unmanaged_folders():
        if len(done) >= AUTO_PER_RUN:
            break
        try:
            r = adopt_folder(fo, dry=True)
        except Exception as ex:
            waiting.append(f"{fo} (error: {str(ex)[:60]})")
            continue
        if r["episodes"] + r["movies"] == 0:
            continue
        if r["left"] or r["dupes"]:
            waiting.append(f"{fo} ({len(r['left'])} file(s) without a certain place)")
            continue
        try:
            adopt_folder(fo, dry=False)
            done.append(fo)
        except Exception as ex:
            waiting.append(f"{fo} (error: {str(ex)[:60]})")
    msg = f"Auto-adopt: moved {len(done)} hand-added folder(s) into Sonarr/Radarr" + (f"; {len(waiting)} need a look: " + "; ".join(waiting[:5]) if waiting else "")
    config.diag_log("ADOPT", msg)
    return True, msg
