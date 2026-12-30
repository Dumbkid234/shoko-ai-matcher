"""Adopt hand-added folders into Sonarr/Radarr.

A pack dropped straight into the library (e.g. '[hchcsen] Mobile Suit Gundam SEED S01 [...]') plays fine through
Shoko but Sonarr/Radarr don't know it: no upgrades, no Release Hunter, no Arr Guard. Adopting it uses what Shoko
already proved by hash:
  - a file whose AniDB entry is a Movie with one TMDB movie id goes to Radarr (the movie is added first if needed,
    without searching). If Radarr already has that film with a file, the pack copy is a duplicate: it is reported, and
    deleted only when asked (delete_dupes) and Radarr's copy is at least as good (resolution, size).
  - every other file goes to the TVDB slot the mapping lists give its AniDB episode, or, when they have none, to the one
    slot its S00Exx number, title or air date prove (_slot_by_evidence); the Sonarr series is added first if
    needed (your anime profile and root folder, monitored, no search).
  - files are MOVED (one import command per series or movie per folder), never copied; anything without a certain slot,
    or whose slot already has a file, stays where it is and is listed.
"""
import collections
import os
import re
import shutil
import time
import unicodedata
import urllib.parse

from . import arrs, config, http_pool, mappings, parser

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


def _ep_meta(eid):
    """-> (type, number, title, air date) of an AniDB episode"""
    def _get():
        e = http_pool.shoko_req("GET", f"/api/v3/Episode/{int(eid)}?includeDataFrom=AniDB", timeout=30) or {}
        a = e.get("AniDB") or {}
        return "Episode" if a.get("Type") == "Normal" else a.get("Type") or "", a.get("EpisodeNumber"), e.get("Name") or "", str(a.get("AirDate") or "")[:10]
    return config.ttl_cached(f"adopt_meta_{int(eid)}", 86400, _get)


_RE_SLOT = re.compile(r"(?<![A-Za-z0-9])S(\d{1,2})E(\d{1,3})(?!\d|-?E\d)", re.I)
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}


def _norm(t):
    return parser.norm_title("".join(c for c in unicodedata.normalize("NFKD", str(t or "")) if not unicodedata.combining(c)))   # Pokémon = Pokemon


def _clean_name(name):
    return _norm(re.sub(r"\[[^\]]*\]|\(\d{4}\)|\.[A-Za-z0-9]{2,4}$", " ", name))


def _part_numbers(t):
    return {_ROMAN.get(w) or int(w) for w in t.split() if w in _ROMAN or (w.isdigit() and len(w) < 3)}


def _show_groups(name, anidb_name, tmdb_shows, sonarr_all):
    """The Sonarr shows a file can belong to, best first: the one with the longest title the file's or AniDB entry's name
    starts with ('Mobile Suit Gundam ZZ', which TVDB ties to Zeta's TMDB show), then those of the same TMDB show."""
    texts = [_clean_name(name) + " ", _norm(anidb_name) + " "]
    pre = [(len(_norm(x.get("title") or "")), x) for x in sonarr_all
           if len(_norm(x.get("title") or "")) >= 8 and any(t.startswith(_norm(x["title"]) + " ") for t in texts)]
    out = [[x for n, x in pre if n == max(m for m, _ in pre)]] if pre else []
    out.append([x for x in sonarr_all if x.get("tmdbId") and int(x["tmdbId"]) in tmdb_shows])
    return [g for g in out if g]


def _slot_by_evidence(name, metas, minutes, show_title, eps):
    """The mapping lists know few specials (Honey and Clover's 'Chapter L' is TVDB S00E01 'Chapter L: Facing the Legend').
    The slot is certain when one of these proves it:
      - the file's own S00Exx number, with the same title, air date or length;
      - every AniDB episode in it has one TVDB episode of the same title;
      - one special of the same day and length; or one special whose words and part number the file name carries.
    -> [Sonarr episodes] or None"""
    norm = _norm
    text, show_w = _clean_name(name), set(norm(show_title).split())
    dates = {m[3] for m in metas if m[3]}

    def same_len(e):
        rt = float(e.get("runtime") or 0)
        return bool(rt and minutes and abs(rt - minutes) <= max(1.5, 0.25 * minutes))

    def near(e):
        # length alone says little (every special of a show runs 24 minutes): the dates may not contradict it
        d = parser.parse_date(e.get("airDate"))
        ds = [x for x in (parser.parse_date(y) for y in dates) if x]
        return not d or not ds or any(abs((d - x).days) <= 60 for x in ds)

    def same_title(m, e):
        a, b = norm(m[2]), norm(e.get("title"))
        if not a or not b or re.fullmatch(r"\d*|ova|movie|tv special|special|web|complete movie|episode s?\d+", a):
            return False
        return a == b or (len(a) >= 7 and len(a.split()) >= 2 and (b.startswith(a + " ") or b.endswith(" " + a)))

    def words_in_name(e):
        t = norm(e.get("title"))
        w = {x for x in t.split() if len(x) >= 4 and x not in show_w}
        return len(w) >= 3 and len(w & set(text.split())) / len(w) >= 0.75 and _part_numbers(t) <= _part_numbers(text)

    by = {(int(e["seasonNumber"]), int(e["episodeNumber"])): e for e in eps}
    hit = _RE_SLOT.search(name)
    if hit and int(hit.group(1)) == 0:
        e = by.get((0, int(hit.group(2))))
        ok = e and (any(same_title(m, e) or parser.titles_genuinely_match(m[2], e.get("title")) for m in metas) or str(e.get("airDate") or "") in dates or (same_len(e) and near(e))
                    or (len(norm(e.get("title"))) >= 8 and norm(e.get("title")) in text) or words_in_name(e))
        return [e] if ok else None
    if not metas or any(m[0] not in ("Episode", "Special", "Other") for m in metas):
        return None   # openings, trailers: no slot unless the file says which
    found = []
    for m in metas:
        c = [e for e in eps if same_title(m, e)]
        if len(c) > 1:
            c = [e for e in c if str(e.get("airDate") or "") == m[3]]
        if len(c) != 1:
            break
        found.append(c[0])
    if len(found) == len(metas) and len({e["id"] for e in found}) == len(metas):
        return found
    own = norm(re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name).rsplit(" - ", 1)[-1]) if " - " in name else ""
    said = [e for e in eps if len(own) >= 10 and len(own.split()) >= 2 and norm(e.get("title")) == own]
    if len(said) == 1:
        return said   # the file's own title: AniDB calls Pokemon Chronicles' 'Of Meowth and Pokemon' 'Episodes 8a and 6b'
    if len(metas) == 1:
        sp = [e for e in eps if int(e["seasonNumber"]) == 0]
        day = [e for e in sp if str(e.get("airDate") or "") in dates]
        if len(day) == 1 and (same_len(day[0]) or words_in_name(day[0])):
            return day
        said = [e for e in sp if words_in_name(e)]
        if len(said) == 1:
            return said
    return None


def _film_by_name(anidb_name, meta, minutes):
    """The TMDB film of a one-part OVA in the film folder ('Megazone 23 PART I' is TMDB's 'Megazone 23'): same year, same
    length (4 minutes or 7%), a shared name, and the part's own title when it has one. -> tmdb id or None"""
    norm, year = parser.norm_title, str(meta[3])[:4]
    if not year.isdigit() or not minutes:
        return None
    base = [w for w in norm(anidb_name).split() if w != "part" and w not in _ROMAN]
    own = {w for w in norm(meta[2]).split() if len(w) >= 3 and w not in ("the", "ova", "movie", "special", "and")}
    hits = []
    for m in http_pool.arr_req("radarr", "GET", f"/api/v3/movie/lookup?term={urllib.parse.quote(' '.join(base))}", timeout=60) or []:
        t = norm(m.get("title"))
        if (int(m.get("year") or 0) == int(year) and base and t.startswith(" ".join(base)) and own <= set(t.split())
                and abs(float(m.get("runtime") or 0) - minutes) <= max(4, 0.07 * minutes)):
            hits.append(int(m["tmdbId"]))
    return hits[0] if len(hits) == 1 else None


def _true_quality(app, name, quality):
    """Radarr reads 'BDRemux' as WEBDL (Megazone 23): a Blu-ray remux by its name keeps its rank. -> quality"""
    now = str(((quality or {}).get("quality") or {}).get("name") or "")
    if not re.search(r"\bBD[ ._-]?Remux\b", name, re.I) or "remux" in now.lower() or "2160" in now or not now.endswith(("1080p", "Unknown")):
        return quality
    want = {"radarr": "Remux-1080p", "sonarr": "Bluray-1080p Remux"}[app]
    d = next((x["quality"] for x in http_pool.arr_req(app, "GET", "/api/v3/qualitydefinition", timeout=30) or [] if (x.get("quality") or {}).get("name") == want), None)
    return dict(quality, quality=d) if d else quality


def remove_emptied():
    """Folders of hand-added packs whose files were all moved out: rmdir only takes truly empty ones, and only those
    untouched for a day (a folder you just made is waiting for its files)."""
    n = 0
    for root in ("/anime", "/Anime Movies"):
        for d in unmanaged_folders(root):
            for p, _, _ in os.walk(os.path.join(root, d), topdown=False):
                try:
                    if time.time() - os.path.getmtime(p) < 86400:
                        continue
                    os.rmdir(p)
                    n += 1
                except OSError:
                    pass
    return n


def _minutes(f):
    try:
        h, m, x = str(f.get("Duration") or "").split(":")
        return int(h) * 60 + int(m) + float(x) / 60
    except Exception:
        return 0.0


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


def _slots(series, cache):
    if series["id"] not in cache:
        eps_all = []
        for _ in range(12):   # a series Sonarr just added gets its episode list a few seconds later
            eps_all = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series['id'])}", timeout=120) or []
            if eps_all:
                break
            import time as _t
            _t.sleep(10)
        cache[series["id"]] = {(int(e["seasonNumber"]), int(e["episodeNumber"])): e for e in eps_all}
    return cache[series["id"]]


def _series_name(f):
    sid = next((x["SeriesID"].get("ID") for x in f.get("SeriesIDs") or []), None)
    if not sid:
        return ""
    return config.ttl_cached(f"adopt_name_{int(sid)}", 86400, lambda: (http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}", timeout=30) or {}).get("Name") or "")


def adopt_folder(folder, dry=True, delete_dupes=False, sonarr_profile=None, only_tvdb=None, root="/anime", strays_of=None, names=None, gaps_only=False):
    """-> report dict. folder: the top folder name inside the library (as Shoko's relative path has it).
    strays_of/names: only these files of a show Sonarr already manages, and only into that show's own empty slots.
    gaps_only: only episodes a managed show is looking for; nothing is added, films are left."""
    mappings.MAPPINGS.refresh_if_needed()
    sonarr_all = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=120) or []
    radarr_all = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=120) or []
    rep = {"folder": folder, "episodes": 0, "movies": 0, "dupes": [], "deleted": [], "left": [], "added": []}
    ep_plan = collections.defaultdict(list)    # series_id -> [(path, [episode ids])]
    mv_plan = {}                                # movie_id -> path
    slots_cache, used = {}, set()
    films_only = root != "/anime"   # Sonarr can't see the film folder
    res = lambda f: int("".join(c for c in str(f.get("Resolution") or "") if c.isdigit()) or 0)
    for rp, f in sorted(_shoko_files(folder), key=lambda x: (-res(x[1]), x[0])):   # the better of two copies gets the slot
        name = rp.rsplit("/", 1)[-1]
        if not name.lower().endswith(_VIDEO) or not os.path.exists(os.path.join(root, rp)):
            continue   # not a video, or already moved/deleted (Shoko's list can lag behind)
        if names is not None and name not in names:
            continue
        refs = [(x["SeriesID"].get("AniDB"), e["ID"]) for x in f.get("SeriesIDs") or [] for e in x.get("EpisodeIDs") or []]
        aids = {a for a, _ in refs if a}
        if not refs or len(aids) != 1:
            rep["left"].append((name, "not identified by Shoko" if not refs else "spans several AniDB entries"))
            continue
        aid = next(iter(aids))
        tmdb = None
        if not strays_of and len(refs) == 1 and _ep_info(refs[0][1])[0] == "Episode":   # not a film's openings or trailers
            tmdb = _tmdb_movie(aid) if _anidb_type(aid) == "Movie" else None
            if not tmdb and films_only:
                tmdb = _film_by_name(_series_name(f), _ep_meta(refs[0][1]), _minutes(f))
        if tmdb and gaps_only:
            continue
        if tmdb:
            m = _radarr_movie(tmdb, radarr_all, dry)
            if m and m.get("hasFile"):
                mf = m.get("movieFile") or {}
                ours = int(f.get("Size") or 0)
                r_res = int(((mf.get("quality") or {}).get("quality") or {}).get("resolution") or 0)
                p_res = int(str(f.get("Resolution") or "0").rstrip("pi") or 0) if str(f.get("Resolution") or "").rstrip("pi").isdigit() else 0
                better = r_res >= p_res and int(mf.get("size") or 0) >= ours
                rep["dupes"].append((name, m.get("title"), "Radarr's copy is at least as good" if better else "the pack's copy may be better"))
                if delete_dupes and better and not dry:
                    os.remove(os.path.join(root, rp))
                    rep["deleted"].append(name)
                continue
            if not m:
                rep["added"].append(f"Radarr: TMDB {tmdb}")
                continue
            if m["id"] in mv_plan:
                rep["left"].append((name, "a second file for the same film"))
                continue
            mv_plan[m["id"]] = os.path.join(root, rp)
            continue
        if films_only:
            rep["left"].append((name, "no film of its own on TMDB"))
            continue
        slots = set()
        for a, eid in refs:
            t, n = _ep_info(eid)
            for tv, ss, ee in mappings.MAPPINGS.resolve_anidb_to_tvdb(a, t, n):
                slots |= {(tv, ss, e1) for e1 in ee}
        tvdbs = {s[0] for s in slots}
        known = next((x for x in sonarr_all if len(tvdbs) == 1 and int(x.get("tvdbId") or 0) == next(iter(tvdbs))), None)
        if not only_tvdb and (not slots or (known and not all((ss, e1) in _slots(known, slots_cache) for _, ss, e1 in slots))):
            tm = {int(t) for x in f.get("SeriesIDs") or [] for t in ((x["SeriesID"].get("TMDB") or {}).get("Show") or [])}
            for group in ([[strays_of]] if strays_of else _show_groups(name, _series_name(f), tm, sonarr_all)):
                got = [(x, _slot_by_evidence(name, [_ep_meta(e) for _, e in refs], _minutes(f), x.get("title"), list(_slots(x, slots_cache).values())))
                       for x in group]
                got = [(x, e) for x, e in got if e]
                if len(got) == 1:
                    x, es = got[0]
                    slots = {(int(x["tvdbId"]), int(e["seasonNumber"]), int(e["episodeNumber"])) for e in es}
                    tvdbs = {int(x["tvdbId"])}
                    break
        if not slots or len(tvdbs) != 1 or (only_tvdb and next(iter(tvdbs)) != int(only_tvdb)):
            rep["left"].append((name, "no TVDB slot in the mapping lists" if not slots else "maps to several TVDB shows"))
            continue
        tvdb = next(iter(tvdbs))
        if strays_of and tvdb != int(strays_of.get("tvdbId") or 0):
            rep["left"].append((name, "belongs to another show"))
            continue
        s = known if gaps_only and known else next((x for x in sonarr_all if int(x.get("tvdbId") or 0) == tvdb), None) if gaps_only \
            else _sonarr_series(tvdb, sonarr_all, sonarr_profile, dry)
        if gaps_only and not s:
            continue
        if not s:
            if dry:
                rep["added"].append(f"Sonarr: TVDB {tvdb}")
                ep_plan[f"new:{tvdb}"].append((name, sorted(slots)))
            else:
                rep["left"].append((name, f"TVDB {tvdb} not found in Sonarr's lookup"))
            continue
        eps = [_slots(s, slots_cache).get((ss, e1)) for _, ss, e1 in sorted(slots)]
        keys = {(s["id"], ss, e1) for _, ss, e1 in slots}
        if not all(eps) or any(e.get("hasFile") for e in eps) or keys & used:
            rep["left"].append((name, "slot already has a file" if all(eps) else "slot not in Sonarr yet"))
            continue
        if gaps_only and not all(e.get("monitored") for e in eps):
            continue
        used |= keys
        ep_plan[s["id"]].append((os.path.join(root, rp), [e["id"] for e in eps]))
    if not dry:
        # Sonarr/Radarr run as the media user: a root-owned pack folder would make every move fail with 'Permission denied'
        top = os.path.join(root, folder)
        for dirpath, dirnames, filenames in os.walk(top) if not strays_of else []:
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
            body.append({"path": path, "seriesId": int(sid), "episodeIds": ep_ids, "quality": _true_quality("sonarr", os.path.basename(path), q), "languages": it.get("languages") or [],
                         "releaseGroup": it.get("releaseGroup") or "", "indexerFlags": 0})
        if body:
            arrs.manual_import("sonarr", body, "move")
            rep["episodes"] += len(body)
    if mv_plan:
        # Radarr can't see the anime share: stage the films inside its own share first (same names), then import from there
        roots = [r.get("path") for r in http_pool.arr_req("radarr", "GET", "/api/v3/rootfolder", timeout=30) or [] if r.get("path")]
        stage = os.path.join(roots[0] if roots else "/Anime Movies", "_adopt", folder)
        if films_only:
            stage = os.path.join(root, folder)   # Radarr sees it where it is
        else:
            os.makedirs(stage, exist_ok=True)
            _media_owner(os.path.dirname(stage), stage)
        for mid in list(mv_plan) if not films_only else []:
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
            body.append({"path": path, "movieId": int(mid), "quality": _true_quality("radarr", os.path.basename(path), q), "languages": it.get("languages") or [],
                         "releaseGroup": it.get("releaseGroup") or "", "indexerFlags": 0})
        arrs.manual_import("radarr", body, "move")
        rep["movies"] = len(body)
    config.diag_log("ADOPT", f"'{folder}': {rep['episodes']} episode file(s) to Sonarr, {rep['movies']} film(s) to Radarr, "
                             f"{len(rep['deleted'])} duplicate film copy/copies deleted, {len(rep['left'])} left in place")
    return rep


AUTO_PER_RUN = 5


def stray_files(series):
    """Video files lying in a show's own folder that Sonarr has no record of, for a show with monitored gaps.
    Kodocha's episodes 52-102 were there as 'S02E01-51' and Kamichu's four 'missing' episodes under the disc's own
    numbers, and the Hunter downloaded them again. -> {file name}"""
    st = series.get("statistics") or {}
    top = series.get("path") or ""
    if int(st.get("episodeFileCount") or 0) >= int(st.get("totalEpisodeCount") or 0) or not os.path.isdir(top):
        return set()
    disk = {n for _, _, fs in os.walk(top) for n in fs if n.lower().endswith(_VIDEO)}
    if len(disk) <= int(st.get("episodeFileCount") or 0):
        return set()
    known = {os.path.basename(f.get("path") or "") for f in
             http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(series['id'])}", timeout=60) or []}
    return disk - known


def adopt_strays(dry=False):
    """Before anything is searched: files already in a show's folder go into the empty episodes Shoko's hash proves
    they are. Nothing is deleted, a filled episode is never touched; files without a certain empty place are
    remembered and left alone. -> [(show, report)]"""
    from . import db
    import json
    seen = set(json.loads(db.get_setting("strays_left", "[]") or "[]"))
    out = []
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=120) or []:
        try:
            names = {n for n in stray_files(s) if f"{s['id']}:{n}" not in seen}
            if not names:
                continue
            r = adopt_folder(os.path.basename(s["path"].rstrip("/")), dry=dry, strays_of=s, names=names)
        except Exception as ex:
            print(f"[WARN] Files Sonarr doesn't know in '{s.get('title')}': {str(ex)[:120]}")
            continue
        out.append((s.get("title"), r))
        # 'not identified' may change once Shoko has hashed the file, so only settled answers are remembered
        seen |= {f"{s['id']}:{n}" for n, why in r["left"] if why in ("slot already has a file", "belongs to another show")}
        if r["episodes"] and not dry:
            config.diag_log("ADOPT", f"'{s.get('title')}': {r['episodes']} file(s) already in its folder now fill missing episodes, nothing downloaded")
    if not dry:
        db.set_setting("strays_left", json.dumps(sorted(seen)[-4000:]))
    return out


def fill_from_packs(dry=False):
    """Before anything is searched: a missing episode that lies in a hand-added pack Sonarr doesn't know is taken from there.
    Pokemon S08E51 and E52 were in the pack's leftover folder: the Hunter fetched a whole season for them, Sonarr put it over 50
    good files, and the new E51 and E52 were removed as second copies. Files are moved, never deleted. -> [(folder, report)]"""
    out = []
    for fo in unmanaged_folders():
        try:
            r = adopt_folder(fo, dry=dry, gaps_only=True)
        except Exception as ex:
            print(f"[WARN] Missing episodes in '{fo[:60]}': {str(ex)[:120]}")
            continue
        if r["episodes"]:
            out.append((fo, r))
            if not dry:
                config.diag_log("ADOPT", f"{r['episodes']} missing episode(s) taken from the pack folder '{fo[:80]}', nothing downloaded")
    return out


def lost_files(known, roots=("/anime", "/Anime Movies"), now=None):
    """Videos on disk for two hours or more that Shoko doesn't list: Jellyfin doesn't show them and no duplicate is seen.
    known: {path under its root}. -> [path]"""
    now, out = now or time.time(), []
    for root in roots:
        for d, _, fs in os.walk(root):
            for f in fs:
                p = os.path.join(d, f)
                if f.lower().endswith(_VIDEO) and os.path.relpath(p, root) not in known:
                    try:
                        if now - os.stat(p).st_ctime > 7200:
                            out.append(p)
                    except OSError:
                        pass
    return sorted(out)


def find_lost():
    """Daily: files Shoko lost are asked for again with a scan of its folders. One it still doesn't list a day later is in its
    database but not in its memory (renamed while it was being added: 'UNIQUE constraint failed: VideoLocal.Hash'), which
    only a restart of Shoko cures: that is said, never done here. -> (ok, message)"""
    import json
    from . import db
    old = json.loads(db.get_setting("shoko_lost", "{}") or "{}")
    if time.time() - int(old.get("at") or 0) < 86400:
        return True, "Looked for files Shoko lost today"
    config.ttl_invalidate("adopt_shoko_index")
    known = {rp for rows in _shoko_index().values() for rp, _ in rows}
    if not known:
        return False, "Shoko lists no files"
    lost = lost_files(known)
    stuck = [p for p in lost if p in set(old.get("files") or [])]
    if lost:
        for fo in http_pool.shoko_req("GET", "/api/v3/ManagedFolder", timeout=20) or []:
            http_pool.shoko_req("GET", f"/api/v3/ManagedFolder/{int(fo['ID'])}/Scan", timeout=60)
    db.set_setting("shoko_lost", json.dumps({"at": int(time.time()), "files": lost[:500]}))
    msg = f"Files Shoko lost: {len(lost)}" + (", scan asked" if lost else "") + (
        f"; {len(stuck)} still lost since yesterday, restart Shoko: " + "; ".join(os.path.basename(p)[:80] for p in stuck[:5]) if stuck else "")
    config.diag_log("SHOKO", msg)
    return True, msg


def unmanaged_folders(root="/anime"):
    """Top-level library folders Sonarr/Radarr don't know (hand-added packs)."""
    app, what = ("sonarr", "series") if root == "/anime" else ("radarr", "movie")
    son = {x["path"].rstrip("/").rsplit("/", 1)[-1] for x in http_pool.arr_req(app, "GET", f"/api/v3/{what}", timeout=120) or []}
    try:
        names = os.listdir(root)
    except Exception:
        return []
    return sorted(d for d in names if os.path.isdir(os.path.join(root, d)) and d not in son and not d.startswith((".", "_"))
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
    for root, fo in [(r, d) for r in ("/anime", "/Anime Movies") for d in unmanaged_folders(r)]:
        if len(done) >= AUTO_PER_RUN:
            break
        try:
            r = adopt_folder(fo, dry=True, root=root)
        except Exception as ex:
            waiting.append(f"{fo} (error: {str(ex)[:60]})")
            continue
        if r["episodes"] + r["movies"] == 0:
            continue
        if r["left"] or r["dupes"]:
            waiting.append(f"{fo} ({len(r['left'])} file(s) without a certain place)")
            continue
        try:
            adopt_folder(fo, dry=False, root=root)
            done.append(fo)
        except Exception as ex:
            waiting.append(f"{fo} (error: {str(ex)[:60]})")
    msg = f"Auto-adopt: moved {len(done)} hand-added folder(s) into Sonarr/Radarr" + (f"; {len(waiting)} need a look: " + "; ".join(waiting[:5]) if waiting else "")
    config.diag_log("ADOPT", msg)
    return True, msg
