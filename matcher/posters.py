"""Poster upgrades: keep the AniDB artwork, get it in high resolution.

AniDB posters are usually the right key visual but small (~240x340). The same artwork often exists in Shoko at
TMDB resolution (1000x1500+), and AniList has a ~460px cover. For each Shoko series whose poster is still the
AniDB one, every candidate is fingerprinted (imgsig: 8x8-block brightness maps, thumbnails only) and compared
with the AniDB poster. Only the SAME artwork qualifies (same brightness layout AND, for colour posters, the same colours; a
greyscale/sepia or recoloured copy of the same layout doesn't count):

  similarity >= 0.90 and >= 1.5x the resolution   -> applied automatically (when Auto-Upgrade is on)
  0.72 .. 0.90                                     -> suggestion with both images side by side
  below 0.72                                       -> different artwork, ignored

Title logos: a copy with a logo or a credits banner scores low on the whole poster (0.74-0.89) though it's the same
artwork. A second, trimmed comparison leaves out the quarter of the grid where the two disagree most: the same
artwork keeps 0.95+ there, different artwork stays under ~0.89, so such a copy counts as the same artwork.

Text: TMDB tags posters that carry a title logo with the logo's language (ja/en/zh...); untagged ones are clean
artwork. A textless copy always wins; one with a logo is only used when no clean copy of the same art exists, and is
swapped for a clean one as soon as one turns up.

More sources: when TMDB and AniList have no larger copy, Kitsu's cover and then TheTVDB's posters (through Sonarr) are
compared the same way and uploaded to Shoko.

Different artwork (review only, never automatic), when no larger copy of the same art exists. It must be the entry's own:
  - a TMDB SEASON poster (not 'Specials') whose season has the entry's episode count, never a show-wide image;
  - a show-wide TMDB poster only when the entry IS the whole show (its episodes are all of the show's), or a film's own;
  - the Kitsu or AniList cover (one page per season there), or TheTVDB's poster of exactly this season.
And no two entries of a series ever share a picture: each suggestion is fingerprinted against the current poster and the
pending suggestion of every other entry of the same show or Shoko group, and again when it is applied.

Applying sets Shoko's preferred poster (Shokofin passes the preferred image to Jellyfin) and refreshes that
item's images in Jellyfin. Undo restores the previous poster. A poster you picked yourself is never touched.
Works with Shoko v5 (preferred image = ID + Source) and v6 (image UIDs; AniList covers can be uploaded).
"""
import concurrent.futures
import json
import os
import re
import time
import zlib
import uuid

from . import config, db, http_pool, imgsig

AUTO_SIM, REVIEW_SIM, MIN_GAIN = 0.90, 0.72, 1.5
TRIM_SAME, TRIM_MIN_LUMA = 0.95, 0.70   # logo-tolerant 'same artwork' (imgsig._trimmed)
RULES = 3                               # raised when new sources or rules make a 'nothing found' worth checking again
BATCH = int(os.environ.get("POSTER_BATCH", "400"))      # series checked per run (oldest checks first)
RECHECK_DAYS = 30
SCAN_MIN = 20
_last = {"ran_at": None, "summary": None}


def last_result():
    return dict(_last)


def _ensure_tables():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS poster_sig (url TEXT PRIMARY KEY, sig_json TEXT NOT NULL, at INTEGER NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS poster_upgrades (series_id INTEGER PRIMARY KEY, name TEXT, status TEXT, "
                  "detail_json TEXT NOT NULL DEFAULT '{}', undo_json TEXT, checked_at INTEGER, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")


# ------------------------------------------------------------------------------------------- Shoko I/O
def has_text(img):
    """TMDB tags a poster with the language of its title logo; untagged = clean artwork."""
    lang = str((img or {}).get("lang") or "").strip().lower()
    return lang not in ("", "none", "null", "xx", "zxx")


def _norm_image(p):
    """Shoko v5 and v6 image DTOs -> one shape."""
    src = str(p.get("Source") or "")
    d = {"source": src, "w": p.get("Width"), "h": p.get("Height"), "preferred": bool(p.get("Preferred")),
         "lang": p.get("LanguageCode"), "disabled": bool(p.get("Disabled"))}
    if p.get("UID"):                                   # Shoko v6
        d.update(v6=True, key=str(p["UID"]), remote=p.get("RemoteURL"), shoko_path=f"/api/v3/Image/{p['UID']}",
                 available=p.get("Available", True))
    else:                                              # Shoko v5
        d.update(v6=False, key=f"{src}:{p.get('ID')}", id=p.get("ID"), rel=p.get("RelativeFilepath"),
                 shoko_path=f"/api/v3/Image/{src}/Poster/{p.get('ID')}", available=True)
    return d


_remote_param = {"q": "?includeRemoteUrl=True"}   # Shoko v6: include each image's source URL (v5 ignores it)


def series_posters(sid):
    try:
        js = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/Images{_remote_param['q']}", timeout=20) or {}
    except RuntimeError as ex:
        if "HTTP 400" not in str(ex) or not _remote_param["q"]:
            raise
        _remote_param["q"] = ""   # this Shoko doesn't know the parameter: ask without it from now on
        js = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/Images", timeout=20) or {}
    return [_norm_image(p) for p in (js.get("Posters") or [])]


def _tmdb_thumb(img, size="w185"):
    """TMDB serves any rendition of a poster: fingerprint the small one instead of downloading the original."""
    url = img.get("remote") or ""
    m = re.search(r"image\.tmdb\.org/t/p/[^/]+/([^/?#]+)$", url)
    name = m.group(1) if m else None
    if not name and img.get("source", "").upper() == "TMDB":
        base = os.path.basename((img.get("rel") or "").replace("\\", "/"))
        name = base if re.fullmatch(r"[A-Za-z0-9]+\.(jpg|jpeg|png)", base or "") else None
    return f"https://image.tmdb.org/t/p/{size}/{name}" if name else None


def _fetch(url_or_path):
    if url_or_path.startswith("/api/"):
        return http_pool.http_bytes("GET", f"{config.SHOKO_URL}{url_or_path}", headers={"apikey": config.SHOKO_KEY}, timeout=30)
    return http_pool.http_bytes("GET", url_or_path, timeout=30)


def _sig_pack(s):
    """A fingerprint is 17 KB of numbers as text and 4 KB compressed; there are 38,000 of them"""
    return zlib.compress(json.dumps(s, separators=(",", ":")).encode(), 6)


def _sig_load(v):
    return json.loads(zlib.decompress(v) if isinstance(v, bytes) else v)   # text: written before v10.173


def pack_old_sigs(batch=500):
    """Compress the fingerprints stored as text, a few at a time. -> how many"""
    n = 0
    while True:
        with db.db_conn() as c:
            rows = c.execute("SELECT url, sig_json FROM poster_sig WHERE typeof(sig_json)='text' LIMIT ?", (batch,)).fetchall()
            if not rows:
                return n
            c.executemany("UPDATE poster_sig SET sig_json=? WHERE url=?", [(_sig_pack(json.loads(r["sig_json"])), r["url"]) for r in rows])
        n += len(rows)


def _sig(url):
    """Fingerprint for an image URL (or Shoko path), cached forever (the bytes behind a URL don't change)."""
    with db.db_conn() as c:
        r = c.execute("SELECT sig_json FROM poster_sig WHERE url=?", (url,)).fetchone()
    if r:
        return _sig_load(r["sig_json"])
    s = imgsig.signature(_fetch(url))
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO poster_sig (url, sig_json, at) VALUES (?, ?, ?)", (url, _sig_pack(s), int(time.time())))
    return s


def fetch_sigs(urls, at_once=6):
    """Fingerprints that are not known yet, several downloads at a time; what fails is tried again one by one later"""
    urls = list(dict.fromkeys(urls))
    with db.db_conn() as c:
        known = {u for u in urls if c.execute("SELECT 1 FROM poster_sig WHERE url=?", (u,)).fetchone()}
    new = [u for u in urls if u not in known]

    def one(u):
        try:
            _sig(u)
        except Exception:
            pass
    if len(new) > 1:
        with concurrent.futures.ThreadPoolExecutor(at_once) as pool:
            list(pool.map(one, new))


def _probe_url(img):
    """Small rendition to fingerprint: TMDB thumbnail if possible, else Shoko's copy, else the remote URL."""
    return _tmdb_thumb(img) or (img["shoko_path"] if img.get("available", True) else img.get("remote"))


# ------------------------------------------------------------------------------------------- analysis
def _anilist_cover(aid):
    try:
        from .anidata import kometa_index, anilist_fetch
        al = (kometa_index()["by_aid"].get(int(aid)) or {}).get("anilist_id")
        if al:
            cov = (anilist_fetch([al]).get(al) or {}).get("coverImage") or {}
            if cov.get("extraLarge"):
                return {"source": "AniList", "key": f"anilist:{al}", "url": cov["extraLarge"], "probe": cov.get("large") or cov["extraLarge"],
                        "w": None, "h": None, "lang": None, "v6": True, "upload": True}
    except Exception:
        pass
    return None


def assess(sid, aid=None, v6_hint=None, ours=None):
    """-> (status, detail). status: candidate | none | custom | no_anidb | error.
    ours: the key of a poster this app applied (re-checking it for a textless copy is not 'custom')."""
    imgs = [i for i in series_posters(sid) if not i["disabled"]]
    ref = next((i for i in imgs if i["source"].lower() == "anidb"), None)
    if not ref:
        return "no_anidb", {"note": "no AniDB poster in Shoko"}
    pref = next((i for i in imgs if i["preferred"]), None)
    if pref and pref["key"] != ref["key"] and pref["key"] != ours:
        return "custom", {"note": f"you already use a {pref['source']} poster", "current": pref["key"]}
    ref_url = _probe_url(ref)
    rs = _sig(ref_url)
    ref_w, ref_h = ref.get("w") or rs["w"], ref.get("h") or rs["h"]
    v6 = ref.get("v6") if v6_hint is None else v6_hint
    cands = [i for i in imgs if i["key"] != ref["key"] and i["source"].lower() != "anidb"]
    if v6 and aid:
        al = _anilist_cover(aid)
        if al:
            cands.append(al)
    scored, more = [], []

    def score(c):
        try:
            url = c.get("probe") or _probe_url(c)
            if not url:
                return
            cs = _sig(url)
            sim, det = imgsig.compare(rs, cs)
            raw = sim
            if (sim < AUTO_SIM and det.get("trim", 0) >= TRIM_SAME and det.get("luma", 0) >= TRIM_MIN_LUMA
                    and not det.get("colour_mismatch")):
                # the same artwork with a title logo / credit banner on one copy: those cells disagree, the rest
                # matches (calibrated on the library: same art 0.95-0.99 trimmed, different art at most ~0.89; 0.94-0.95 stays for review)
                sim = round(max(sim, det["trim"] - 0.04), 3)
            w, h = c.get("w"), c.get("h")
            if c.get("upload") and not w:            # another site: real size of the cover that would be uploaded
                big = _sig(c["url"])
                c["w"], c["h"] = w, h = big["w"], big["h"]
                if not _poster_shaped(w, h):
                    return
            gain = round((w or 0) / ref_w, 2) if w and ref_w else None
            scored.append({"key": c["key"], "source": c["source"], "w": w, "h": h, "lang": c.get("lang"), "text": None if c.get("upload") else has_text(c), "sim": sim, "gain": gain,
                           "colour": det.get("colour"), "colour_mismatch": det.get("colour_mismatch"),
                           "raw_sim": raw, "trim": det.get("trim"),
                           "url": c.get("url") or c.get("remote") or c.get("shoko_path"), "probe": url, "upload": bool(c.get("upload")),
                           "preview": (_tmdb_thumb(c, "w342") if not c.get("upload") else c.get("preview") or c.get("probe")) or url,
                           "available": c.get("available", True),
                           "id": c.get("id"), "v6": c.get("v6")})
        except Exception as ex:
            scored.append({"key": c["key"], "source": c["source"], "error": str(ex)[:120]})

    def usable():      # a copy that only adds a title logo to the artwork you have (it matches just when that part is left out) is no gain
        return [s for s in scored if "sim" in s and s["sim"] >= REVIEW_SIM and (s["gain"] or 0) >= MIN_GAIN
                and not (s.get("text") and (s.get("raw_sim") or 0) < AUTO_SIM and (ref_w or 0) >= 300)]

    for c in cands:
        score(c)
    good = usable()
    if v6 and aid and not any(s["sim"] >= AUTO_SIM for s in good):
        more = [dict(c, own="its AniList page") for c in cands if c["source"] == "AniList"]
        for source in (_kitsu_cover, _tvdb_posters):
            found = source(aid)
            more += found
            for c in found:
                score(c)
            good = usable()
            if any(s["sim"] >= AUTO_SIM for s in good):
                break
    try:
        # different artwork only when nothing shows the same one larger: a sure match needs no alternatives
        # (a larger copy that carries a title logo still lists clean ones)
        same = {s["key"] for s in scored if (s.get("sim") or 0) >= REVIEW_SIM}
        uniq = (unique_alternatives(sid, imgs, ref_w, same, more)
                if v6 and not any(s["sim"] >= AUTO_SIM and not s.get("text") for s in good) else [])
    except Exception as ex:
        uniq = []
        config.diag_log("POSTERS", f"alternative artwork lookup failed for series {sid}: {str(ex)[:120]}")
    detail = {"ref": {"key": ref["key"], "w": ref_w, "h": ref_h, "probe": ref_url, "id": ref.get("id"), "source": ref["source"]},
              "current": pref["key"] if pref else None, "v6": bool(v6), "rules": RULES,
              "checked": sorted(({k: s.get(k) for k in ("source", "w", "sim", "lang", "colour", "colour_mismatch", "error") if s.get(k) is not None}
                                 for s in scored), key=lambda s: -(s.get("sim") or -1))[:8]}
    if uniq:
        detail["unique_alts"] = uniq
    if not good:
        if uniq:   # no larger copy of the same art, but unique clean artwork to review
            detail["best"], detail["alternatives"] = uniq[0], uniq[1:3]
            return "candidate", detail
        return "none", detail
    # same artwork first, then a clean (textless) copy over one with a title logo, then resolution
    good.sort(key=lambda s: (s["sim"] < AUTO_SIM, bool(s.get("text")), -(s["w"] or 0), -s["sim"]))
    detail["best"], detail["alternatives"] = good[0], good[1:4]
    if detail["best"].get("text") and uniq:
        detail["alternatives"] = (good[1:3] + uniq)[:4]
    return "candidate", detail


def _poster_shaped(w, h):
    """Covers on other sites can be squares or banners (Kitsu's Boruto cover is 600x600). -> bool"""
    return bool(w and h and 0.6 <= w / h <= 0.8)


def _upload_cand(source, key, url, probe=None, **more):
    return {"source": source, "key": key, "url": url, "probe": probe or url, "w": None, "h": None, "lang": None, "v6": True, "upload": True, **more}


def _kitsu_cover(aid):
    try:
        from . import animedb
        kid = (animedb.by_id(anidb_id=int(aid)) or {}).get("kitsu_id")
        if kid:
            raw = http_pool.http_bytes("GET", f"https://kitsu.app/api/edge/anime/{int(kid)}?fields[anime]=posterImage",
                                       headers={"Accept": "application/vnd.api+json"}, timeout=15)
            p = ((json.loads(raw).get("data") or {}).get("attributes") or {}).get("posterImage") or {}
            if p.get("original"):
                return [_upload_cand("Kitsu", f"kitsu:{kid}", p["original"], preview=p.get("medium") or p.get("large"), own="its Kitsu page")]
    except Exception as ex:
        print(f"[WARN] Posters: Kitsu lookup for AniDB {aid}: {str(ex)[:100]}")
    return []


def _tvdb_posters(aid):
    """TheTVDB posters Sonarr knows for this entry's show. 'own' is set only on the poster of the one season the
    mapping list gives this entry, when no other AniDB entry is mapped to that season (split cours share it)."""
    if not config.ANIME_SONARR_URL:
        return []
    try:
        from .anidata import kometa_index
        idx = kometa_index()["by_aid"]
        rec = idx.get(int(aid)) or {}
        tv, sn = rec.get("tvdb_id"), rec.get("tvdb_season")
        shows = config.ttl_cached("sonarr_season_images", 3600, lambda: {int(x.get("tvdbId") or 0): x for x in http_pool.arr_req(
            "sonarr", "GET", "/api/v3/series?includeSeasonImages=true", timeout=120) or []})
        ser = shows.get(int(tv or 0))
        if not ser:
            return []
        alone = sn and sn > 0 and sum(1 for r in idx.values() if r.get("tvdb_id") == tv and r.get("tvdb_season") == sn) == 1
        out = []
        for n, holder in [(None, ser)] + [(int(x.get("seasonNumber") or 0), x) for x in ser.get("seasons") or []]:
            for i in holder.get("images") or []:
                if i.get("coverType") == "poster" and str(i.get("remoteUrl") or "").startswith("http"):
                    own = f"TheTVDB season {sn}" if alone and n == sn else None
                    out.append(_upload_cand("TheTVDB", "tvdb:" + i["remoteUrl"].rsplit("/", 1)[-1], i["remoteUrl"], own=own))
        return out
    except Exception as ex:
        print(f"[WARN] Posters: TheTVDB lookup for AniDB {aid}: {str(ex)[:100]}")
        return []


# -------------------------------------------------------------------------------- one picture per season
_family = {"at": 0.0, "of": {}, "members": {}}


def _family_of(sid):
    """The other entries of the same series: linked to the same TMDB show, or in the same top Shoko group. -> [series id]"""
    if time.time() - _family["at"] > 1800:
        from .anidata import shoko_list_all
        of, members = {}, {}
        for x in shoko_list_all("/api/v3/Series"):
            ids = x.get("IDs") or {}
            if not ids.get("ID"):
                continue
            keys = [f"tmdb:{t}" for t in (ids.get("TMDB") or {}).get("Show") or []]
            if ids.get("TopLevelGroup") or ids.get("ParentGroup"):
                keys.append(f"group:{ids.get('TopLevelGroup') or ids.get('ParentGroup')}")
            of[int(ids["ID"])] = keys
            for k in keys:
                members.setdefault(k, set()).add(int(ids["ID"]))
        _family.update(at=time.time(), of=of, members=members)
    return sorted({m for k in _family["of"].get(int(sid), []) for m in _family["members"].get(k, ())} - {int(sid)})


def _shown_by(sids, pending=True):
    """{series id: [(what, fingerprint)]}: the poster each entry shows now, plus the different artwork already
    suggested for it (so two seasons are never offered the same picture)."""
    out = {}
    with db.db_conn() as c:
        rows_ = [dict(r) for i in range(0, len(sids), 500) for r in c.execute(
            f"SELECT series_id, name, status, detail_json FROM poster_upgrades WHERE series_id IN ({','.join('?' * len(sids[i:i + 500]))})", sids[i:i + 500])]
    for r in rows_:
        d = json.loads(r["detail_json"] or "{}")
        ap, urls = d.get("applied") or {}, []
        if r["status"] == "applied" and (ap.get("probe") or ap.get("url")):
            urls.append(("the poster", ap.get("probe") or ap["url"]))
        elif r["status"] == "custom" and d.get("current") and ":" not in str(d["current"]):
            urls.append(("the poster", f"/api/v3/Image/{d['current']}"))
        elif (d.get("ref") or {}).get("probe"):
            urls.append(("the poster", d["ref"]["probe"]))
        b = d.get("best") or {}
        if pending and r["status"] == "candidate" and b.get("alt") and b.get("probe"):
            urls.append(("the suggestion", b["probe"]))
        for what, u in urls:
            try:
                out.setdefault(int(r["series_id"]), []).append((f"{what} of '{r['name']}'", _sig(u)))
            except Exception:
                pass
    return out


def _repeats(sig, shown):
    """The other entry whose poster shows the same picture as this fingerprint. -> 'the poster of ...' or ''"""
    for entries in shown.values():
        for what, other in entries:
            sim, det = imgsig.compare(sig, other)
            if sim >= REVIEW_SIM or (det.get("trim", 0) >= TRIM_SAME - 0.02 and det.get("luma", 0) >= TRIM_MIN_LUMA):
                return what
    return ""


GUESSED = ("", "None", "FirstAvailable")     # Shoko's ratings for "no idea, the first free one"


def is_guess(ratings, titles=(), linked=()):
    """Shoko linked this entry to a TMDB show or film without evidence: most episodes only got the first free one, or only the
    date fits while the names have no word in common (VOTOMS: Case;Irvine is linked to a Naruto OVA). -> bool"""
    ratings = [str(r or "") for r in ratings]
    if not ratings:
        return False
    if sum(r in GUESSED for r in ratings) * 2 > len(ratings):
        return True
    if any("Title" in r for r in ratings) or not titles or not linked:
        return False
    words = lambda ts: {w for t in ts for w in re.findall(r"[^\W_]{3,}", str(t).lower())} - {"the", "and", "ova", "movie", "special", "season"}
    a, b = words(titles), words(linked)
    return bool(a and b) and not a & b


def guessed_link(sid):
    """is_guess() for the entry's link in Shoko; False when Shoko can't be asked. -> bool"""
    def _get():
        for kind, path in (("Show", "Show/CrossReferences/Episode?pageSize=0"), ("Movie", "Movie/CrossReferences")):
            x = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/TMDB/{path}", timeout=20) or []
            x = x.get("List") or [] if isinstance(x, dict) else x
            if not x:
                continue
            ratings = [r.get("Rating") for r in x]
            if any("Title" in str(r) for r in ratings):
                return is_guess(ratings)
            ser = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}?includeDataFrom=AniDB", timeout=20) or {}
            titles = [t.get("Name") for t in (ser.get("AniDB") or {}).get("Titles") or [] if t.get("Language") in ("en", "x-jat")]
            linked = [m.get("Title") for m in http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/TMDB/{kind}", timeout=20) or []]
            return is_guess(ratings, titles, linked)
        return False
    try:
        return config.ttl_cached(f"guessed_link:{int(sid)}", 86400, _get)
    except Exception as ex:
        print(f"[WARN] Posters: TMDB link of series {sid} could not be checked: {str(ex)[:100]}")
        return False


def looks_right(sid, aid, name, cover, cand, part=False):
    """May this artwork, which differs from the entry's cover, be suggested? -> True, False, or None when it can't look"""
    from . import look
    if not aid or not cover:
        return None
    try:
        r = look.judge(cand["key"], cover, cand.get("preview") or cand.get("url"), name, aid, part)
    except Exception:
        return None
    return None if r is None else not look.plainly_wrong(r)


def unique_alternatives(sid, imgs, ref_w, same_art_keys, extra=()):
    """Different, larger artwork that is this entry's own (see the module notes) and that no other entry of its series
    shows or is being offered. extra: per-season covers from other sites ('own' says whose). -> up to 3, best first"""
    ser = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}", timeout=20) or {}
    eps = int(((ser.get("Sizes") or {}).get("Total") or {}).get("Episodes") or 0)
    tmdb = (ser.get("IDs") or {}).get("TMDB") or {}
    seasons = [s for s in (http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/TMDB/Season", timeout=20) or [])
               if int(s.get("SeasonNumber") or 0) > 0]
    by_key = {i["key"]: i for i in imgs}
    pool, min_w = [], (ref_w or 400) * MIN_GAIN
    if guessed_link(sid):      # the pictures of a show or film that may be another one
        seasons, tmdb = [], {}

    def add(img, whose):
        if (img["key"] in same_art_keys or img["key"] not in by_key or has_text(img) or img.get("disabled")
                or not img.get("w") or img["w"] < min_w or not _poster_shaped(img["w"], img.get("h")) or any(x["key"] == img["key"] for x in pool)):
            return
        pool.append({"key": img["key"], "source": img["source"], "season": whose, "w": img["w"], "h": img.get("h"), "lang": None,
                     "text": False, "alt": True, "sim": None, "gain": round(img["w"] / (ref_w or 400), 2),
                     "url": img.get("remote") or img.get("shoko_path"), "probe": _probe_url(img),
                     "preview": _tmdb_thumb(img, "w342") or _probe_url(img), "available": img.get("available", True), "v6": True})

    shows = {int(s["ShowID"]) for s in seasons if s.get("ShowID")}
    if eps and shows:
        shared, all_eps = set(), {}
        for show_id in shows:
            js = http_pool.shoko_req("GET", f"/api/v3/TMDB/Show/{show_id}/Images{_remote_param['q']}", timeout=20) or {}
            shared |= {_norm_image(p)["key"] for p in (js.get("Posters") or [])}
            sh = http_pool.shoko_req("GET", f"/api/v3/TMDB/Show/{show_id}/Season?pageSize=0", timeout=20) or []
            sh = sh.get("List") or [] if isinstance(sh, dict) else sh
            all_eps[show_id] = sum(int(x.get("EpisodeCount") or 0) for x in sh if int(x.get("SeasonNumber") or 0) > 0)
        for s in seasons:
            if abs(int(s.get("EpisodeCount") or 0) - eps) > 1:
                continue   # this TMDB season is not (only) this entry
            js = http_pool.shoko_req("GET", f"/api/v3/TMDB/Season/{s['ID']}/Images{_remote_param['q']}", timeout=20) or {}
            for p in js.get("Posters") or []:
                img = _norm_image(p)
                if img["key"] not in shared:
                    add(img, f"TMDB {s.get('Title') or 'season'}")
        if len(shows) == 1 and abs(all_eps[next(iter(shows))] - eps) <= 1:
            for img in imgs:   # the entry is the whole show: the show's posters are its own
                if img["source"].upper() == "TMDB":
                    add(img, "this show")
    elif len(tmdb.get("Movie") or []) == 1 and not tmdb.get("Show"):
        for img in imgs:
            if img["source"].upper() == "TMDB":
                add(img, "this film")
    pool.sort(key=lambda a: -(a["w"] or 0))
    late = []
    for c in extra:
        if c.get("own") and c["key"] not in same_art_keys and (c.get("w") or 0) >= min_w and _poster_shaped(c.get("w"), c.get("h")):
            late.append({"key": c["key"], "source": c["source"], "season": c["own"], "w": c["w"], "h": c["h"], "lang": None, "text": None,
                         "alt": True, "sim": None, "gain": round(c["w"] / (ref_w or 400), 2), "url": c["url"], "probe": c["probe"],
                         "preview": c.get("preview") or c["probe"], "available": True, "v6": True, "upload": True})
    late.sort(key=lambda a: -(a["w"] or 0))
    if not pool and not late:
        return []
    shown, out, mine = _shown_by(_family_of(sid)), [], {}
    cover = next((_probe_url(i) for i in imgs if i["source"].lower() == "anidb"), None)
    aid, wrong = (ser.get("IDs") or {}).get("AniDB"), 0
    for a in pool[:12] + late:   # clean artwork first; whether another site's cover carries a title isn't known
        try:
            sg = _sig(a["probe"])
        except Exception:
            continue
        if imgsig.flaw(sg) or _repeats(sg, shown) or _repeats(sg, mine):
            continue
        if looks_right(sid, aid, ser.get("Name") or "", cover, a) is False:
            wrong += 1
            if wrong == 3:     # a look takes over a minute
                break
            continue
        mine[a["key"]] = [("another suggestion", sg)]
        out.append(a)
        if len(out) == 3:
            break
    return out


# --------------------------------------------------------------------------------------------- scan
def scan(batch=None, auto=None):
    """Check the least recently checked series (batch at a time); auto-apply strong matches if enabled."""
    _ensure_tables()
    batch = batch or BATCH
    auto = (db.get_setting("poster_auto", "true").lower() != "false") if auto is None else auto
    from .anidata import shoko_list_all
    series = {}
    for s in shoko_list_all("/api/v3/Series"):
        ids = s.get("IDs") or {}
        if ids.get("ID"):
            series[int(ids["ID"])] = (s.get("Name") or f"Series #{ids['ID']}", int(ids.get("AniDB") or 0))
    now = int(time.time())
    with db.db_conn() as c:
        seen = {r["series_id"]: dict(r) for r in c.execute("SELECT series_id, status, checked_at, json_extract(detail_json, '$.rules') AS rules FROM poster_upgrades")}
    due = [sid for sid in series if sid not in seen or seen[sid]["status"] == "error"
           or (seen[sid]["status"] in ("none", "candidate") and int(seen[sid]["rules"] or 0) < RULES)
           or (seen[sid]["status"] not in ("applied", "dismissed") and now - (seen[sid]["checked_at"] or 0) > RECHECK_DAYS * 86400)]
    due.sort(key=lambda x: (seen.get(x, {}).get("status") != "candidate", seen.get(x, {}).get("checked_at") or 0, x))   # what waits for you first
    todo = due[:batch]
    counts = {"candidate": 0, "none": 0, "custom": 0, "no_anidb": 0, "error": 0, "applied": 0, "cleaned": 0}
    # posters this app applied that carry a title logo: look for a clean copy (once, then every RECHECK_DAYS)
    with db.db_conn() as c:
        texty = [r["series_id"] for r in c.execute("SELECT series_id, detail_json, checked_at FROM poster_upgrades WHERE status='applied'")
                 if r["series_id"] in series and has_text(json.loads(r["detail_json"]).get("applied"))
                 and (not json.loads(r["detail_json"]).get("text_checked") or now - (r["checked_at"] or 0) > RECHECK_DAYS * 86400)]
    for n, sid in enumerate(texty[:batch], 1):
        if n % 10 == 1:
            config.set_state(progress=f"Posters: looking for clean copies {n}/{min(batch, len(texty))}")
        try:
            counts["cleaned"] += int(make_textless(sid, series[sid][1], auto=auto))
        except Exception as ex:
            print(f"[WARN] Posters: clean-copy check failed for {series[sid][0]}: {str(ex)[:160]}")
    first_error, began = None, time.time()
    for n, sid in enumerate(list(todo), 1):
        if time.time() - began > SCAN_MIN * 60:      # looking at pictures is slow: the Hunter gets its turn, the rest is due next run
            todo = todo[:n - 1]
            break
        name, aid = series[sid]
        if n % 10 == 1:
            config.set_state(progress=f"Posters: {n}/{len(todo)} {name[:60]}")
        try:
            status, detail = assess(sid, aid)
        except Exception as ex:
            status, detail = "error", {"note": str(ex)[:200]}
            first_error = first_error or f"{name}: {str(ex)[:160]}"
        counts[status] = counts.get(status, 0) + 1
        with db.db_conn() as c:
            old = c.execute("SELECT json_extract(detail_json, '$.rejected') FROM poster_upgrades WHERE series_id=?", (sid,)).fetchone()
            if old and old[0]:
                detail["rejected"] = json.loads(old[0])      # taken down once, never again
            c.execute("INSERT INTO poster_upgrades (series_id, name, status, detail_json, checked_at) VALUES (?, ?, ?, ?, ?) "
                      "ON CONFLICT(series_id) DO UPDATE SET name=excluded.name, status=excluded.status, detail_json=excluded.detail_json, "
                      "checked_at=excluded.checked_at, updated_at=CURRENT_TIMESTAMP", (sid, name, status, json.dumps(detail), now))
        b = detail.get("best") if status == "candidate" else None
        if auto and b and not b.get("alt") and (b.get("sim") or 0) >= AUTO_SIM and (b["gain"] or 0) >= MIN_GAIN:
            try:
                apply(sid, auto=True, sync=False)
                counts["applied"] += 1
            except Exception as ex:
                print(f"[WARN] Poster auto-upgrade failed for {name}: {str(ex)[:160]}")
    left = max(0, len(due) - len(todo))
    jf = push_to_jellyfin()          # everything applied but not yet confirmed in Jellyfin, incl. this run's upgrades
    if not todo:
        summary = ((f"Posters: {counts['cleaned']} swapped for a copy without the title logo; " if counts["cleaned"] else "Posters: ")
                   + "every series was checked recently; nothing due (new series are checked on the next run)" + (f". {jf}" if jf else ""))
        _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary)
        return True, summary
    summary = (f"Posters: checked {len(todo)} series: {counts['applied']} upgraded automatically, "
               + (f"{counts['cleaned']} swapped for a copy without the title logo, " if counts["cleaned"] else "") +
               f"{counts['candidate'] - counts['applied']} to review, {counts['none']} with nothing better found, "
               f"{counts['custom']} already custom" + (f", {counts['no_anidb']} without an AniDB poster" if counts["no_anidb"] else "")
               + (f", {counts['error']} error(s), retried next run (first: {first_error})" if counts["error"] else "") + (f"; {left} more next run" if left else "")
               + (f". {jf}" if jf else ""))
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary)
    config.diag_log("POSTERS", summary)
    config.set_state(progress=summary)
    return True, summary


def make_textless(sid, aid=None, auto=True):
    """An applied poster carries a title logo: re-check its candidates and switch to a clean copy of the same artwork
    when one exists (auto), else keep it and list unique clean alternatives for review. -> True when switched."""
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM poster_upgrades WHERE series_id=? AND status='applied'", (int(sid),)).fetchone()
    if not r:
        return False
    d = json.loads(r["detail_json"])
    cur = d.get("applied") or {}
    status, nd = assess(sid, aid, d.get("v6"), ours=cur.get("key"))
    now = int(time.time())
    best = nd.get("best") if status == "candidate" else None
    # an AniList cover isn't a Shoko image yet (it has to be uploaded first): never auto-switched here, it stays a
    # suggestion that Apply uploads properly
    switch = (auto and best and not best.get("alt") and not best.get("text") and not best.get("upload")
              and (best.get("sim") or 0) >= AUTO_SIM and (best.get("gain") or 0) >= MIN_GAIN and best["key"] != cur.get("key"))
    if switch:
        _set_preferred(int(sid), best, d.get("v6"))
        ensure_available(int(sid), best["key"], d.get("v6"))
        d.update(applied=best, auto=True, synced=None, sync_missing=None, replaced_text=cur)
        config.diag_log("POSTERS", f"Auto: '{r['name']}' poster swapped for a copy without the title logo ({best.get('w')}x{best.get('h')}, same artwork {best['sim']:.2f})")
    d.update(text_checked=now, unique_alts=nd.get("unique_alts") or [],
             alternatives=[a for a in ([nd.get("best")] + (nd.get("alternatives") or [])) if a and not a.get("text") and a.get("key") != (d.get("applied") or {}).get("key")][:4])
    with db.db_conn() as c:
        c.execute("UPDATE poster_upgrades SET detail_json=?, checked_at=?, updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (json.dumps(d), now, int(sid)))
    return bool(switch)


# ------------------------------------------------------------------------------------------- actions
def _multipart(field, filename, data, ctype):
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def _set_preferred(sid, img, v6):
    if v6:
        http_pool.shoko_req("PUT", f"/api/v3/Series/{sid}/Images/Primary/Default", payload={"ID": img["key"]}, timeout=30)
    else:
        src, iid = img["key"].split(":", 1)
        http_pool.shoko_req("PUT", f"/api/v3/Series/{sid}/Images/Poster", payload={"ID": int(iid), "Source": src}, timeout=30)


def ensure_available(sid, key, v6):
    """Shokofin only hands Jellyfin images that Shoko has downloaded. On Shoko v6 a listed TMDB poster may not be:
    download it now. -> True when Shoko has the file (or can't tell: v5 lists only downloaded images)."""
    if not v6 or not key or ":" in str(key):
        return True
    img = next((i for i in series_posters(sid) if i["key"] == key), None)
    if img is None:
        return False
    if img.get("available", True):
        return True
    http_pool.shoko_req("POST", f"/api/v3/Image/Management/{key}/Download", timeout=120)
    img = next((i for i in series_posters(sid) if i["key"] == key), None)
    return bool(img and img.get("available", True))


def _clear_preferred(sid, v6):
    path = f"/api/v3/Series/{sid}/Images/Primary/Default" if v6 else f"/api/v3/Series/{sid}/Images/Poster"
    http_pool.shoko_req("DELETE", path, timeout=30)


def apply(sid, auto=False, key=None, sync=True):
    """Make the best (or the chosen) candidate Shoko's preferred poster, then refresh Jellyfin."""
    _ensure_tables()
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM poster_upgrades WHERE series_id=?", (int(sid),)).fetchone()
    if not r or r["status"] not in ("candidate", "applied") or (r["status"] == "applied" and not key):
        return False, "No poster upgrade waiting for this series"
    d = json.loads(r["detail_json"])
    pool = ([d.get("best")] if r["status"] == "candidate" else []) + d.get("alternatives", []) + d.get("unique_alts", [])
    best = d.get("best") if not key else next((x for x in pool if x and x["key"] == key), None)
    if not best:
        return False, "That poster isn't one of the suggestions"
    v6 = d.get("v6")
    if best.get("alt"):
        same = _repeats(_sig(best["probe"]), _shown_by(_family_of(sid), pending=False))
        if same:
            return False, f"Not applied: it is the same picture as {same}. Pick another one, or dismiss this suggestion"
    if best.get("upload"):
        if not v6:
            return False, "Uploading a cover needs Shoko v6"
        data = _fetch(best["url"])
        body, ctype = _multipart("file", f"{str(best['source']).lower()}-cover.jpg", data, "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
        http_pool.http_bytes("POST", f"{config.SHOKO_URL}/api/v3/Series/{sid}/Images/Primary/Upload?preferred=true",
                             headers={"apikey": config.SHOKO_KEY, "Content-Type": ctype}, body=body, timeout=60)
    else:
        _set_preferred(sid, best, v6)
        if not ensure_available(sid, best["key"], v6):
            print(f"[WARN] Posters: Shoko couldn't download the {best['source']} poster for '{r['name']}'; Jellyfin will keep the old one")
    undo = {"previous": d.get("current"), "v6": v6} if r["status"] == "candidate" else json.loads(r["undo_json"] or "{}")
    with db.db_conn() as c:
        c.execute("UPDATE poster_upgrades SET status='applied', undo_json=?, detail_json=?, updated_at=CURRENT_TIMESTAMP WHERE series_id=?",
                  (json.dumps(undo), json.dumps(dict(d, applied=best, auto=auto)), int(sid)))
    jf = sync_jellyfin([int(sid)]) if sync else ""
    what = f"different artwork, from {best.get('season') or 'this season'}" if best.get("alt") else f"same artwork, {best['sim']:.2f}"
    msg = (f"'{r['name']}': poster upgraded to {best['source']} {best.get('w') or '?'}x{best.get('h') or '?'} ({what}"
           + (", with a title logo" if best.get("text") else "" if best.get("upload") else ", no text") + ")" + (f"; {jf}" if jf else ""))
    config.diag_log("POSTERS", ("Auto: " if auto else "") + msg)
    return True, msg


def undo(sid):
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM poster_upgrades WHERE series_id=? AND status='applied'", (int(sid),)).fetchone()
    if not r:
        return False, "Nothing to undo"
    u, d = json.loads(r["undo_json"] or "{}"), json.loads(r["detail_json"])
    if u.get("previous"):
        _set_preferred(int(sid), {"key": u["previous"]}, u.get("v6"))
    else:
        _clear_preferred(int(sid), u.get("v6"))
    with db.db_conn() as c:
        c.execute("UPDATE poster_upgrades SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (int(sid),))
    sync_jellyfin([int(sid)], mark=False)
    return True, f"'{r['name']}': back to the {(d.get('ref') or {}).get('source') or 'previous'} poster (won't be suggested again)"


def dismiss(sid):
    with db.db_conn() as c:
        c.execute("UPDATE poster_upgrades SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE series_id=? AND status='candidate'", (int(sid),))
    return True, "Dismissed: this series keeps its poster"


def apply_all_strong():
    with db.db_conn() as c:
        rows = [r["series_id"] for r in c.execute("SELECT series_id, detail_json FROM poster_upgrades WHERE status='candidate'")
                if ((json.loads(r["detail_json"]).get("best") or {}).get("sim") or 0) >= AUTO_SIM]
    done = 0
    for sid in rows:
        try:
            done += int(apply(sid, sync=False)[0])
        except Exception as ex:
            print(f"[WARN] Poster upgrade {sid} failed: {str(ex)[:120]}")
    jf = push_to_jellyfin()
    return True, f"Upgraded {done} poster(s) with a strong same-artwork match" + (f". {jf}" if jf else "")


# ------------------------------------------------------------------------------------------- Jellyfin
_jf_map = {"at": 0, "by_series": {}, "by_group": {}}


def _jf_headers():
    return {"Authorization": f'MediaBrowser Client="shoko-ai-matcher", Version="{config.VERSION}", Token="{config.JELLYFIN_KEY}"'}


def _jf_enabled():
    return bool(config.JELLYFIN_URL and config.JELLYFIN_KEY) and db.get_setting("poster_jf_refresh", "true").lower() != "false"


def _clear_shokofin_cache():
    """Shokofin keeps Shoko's answers up to 2 hours: run its 'Clear Plugin Cache' task so the refresh sees the new
    preferred poster. -> True when the task ran (or wasn't needed)."""
    try:
        tasks = http_pool.http_json("GET", f"{config.JELLYFIN_URL}/ScheduledTasks", headers=_jf_headers(), timeout=20) or []
        t = next((t for t in tasks if t.get("Key") == "ShokoClearPluginCache"), None)
        if not t:
            return False
        http_pool.http_bytes("POST", f"{config.JELLYFIN_URL}/ScheduledTasks/Running/{t['Id']}", headers=_jf_headers(), timeout=20)
        for _ in range(30):
            time.sleep(1)
            st = http_pool.http_json("GET", f"{config.JELLYFIN_URL}/ScheduledTasks/{t['Id']}", headers=_jf_headers(), timeout=10) or {}
            if st.get("State") == "Idle":
                return True
        return True
    except Exception as ex:
        print(f"[WARN] Posters: couldn't clear Shokofin's cache ({str(ex)[:100]}); Jellyfin may show the old poster for up to 2 hours")
        return False


def _jf_items(sids):
    if time.time() - _jf_map["at"] > 600:
        js = http_pool.http_json("GET", f"{config.JELLYFIN_URL}/Items?Recursive=true&IncludeItemTypes=Series,Season,Movie,BoxSet"
                                 "&Fields=ProviderIds&EnableImages=false&EnableUserData=false", headers=_jf_headers(), timeout=90) or {}
        by, byg = {}, {}
        for it in js.get("Items") or []:
            pids = it.get("ProviderIds") or {}
            for key, dest in (("Shoko Series", by), ("Shoko Group", byg)):
                for x in str(pids.get(key) or "").split(","):
                    if x.strip().isdigit():
                        dest.setdefault(int(x), []).append(it["Id"])
        _jf_map.update(at=time.time(), by_series=by, by_group=byg)
    out = {}
    for sid in sids:
        ids = list(_jf_map["by_series"].get(int(sid), []))
        # Shoko Group structure: the Jellyfin show is the group and takes its poster from the group's main series
        try:
            g = (http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}", timeout=10) or {}).get("IDs") or {}
            for gid in {g.get("ParentGroup"), g.get("TopLevelGroup")} - {None}:
                ids += [i for i in _jf_map["by_group"].get(int(gid), []) if i not in ids]
        except Exception:
            pass
        out[sid] = ids
    return out


def sync_jellyfin(sids, mark=True):
    """Clear Shokofin's cache once, then make Jellyfin re-pull the images of these series' items."""
    if not sids or not _jf_enabled():
        return ""
    try:
        cleared = _clear_shokofin_cache()
        items = _jf_items(sids)
        n_items, missing = 0, 0
        for sid, ids in items.items():
            for iid in ids:
                http_pool.http_bytes("POST", f"{config.JELLYFIN_URL}/Items/{iid}/Refresh?Recursive=false&MetadataRefreshMode=Default"
                                     "&ImageRefreshMode=FullRefresh&ReplaceAllImages=true&ReplaceAllMetadata=false", headers=_jf_headers(), timeout=30)
                n_items += 1
            missing += 0 if ids else 1
            if mark and not ids:   # not in Jellyfin (yet): try again tomorrow, don't clear Shokofin's cache every run
                with db.db_conn() as c:
                    r = c.execute("SELECT detail_json FROM poster_upgrades WHERE series_id=?", (int(sid),)).fetchone()
                    if r:
                        d = json.loads(r["detail_json"])
                        d["sync_missing"] = int(time.time())
                        c.execute("UPDATE poster_upgrades SET detail_json=? WHERE series_id=?", (json.dumps(d), int(sid)))
            if mark and ids:
                with db.db_conn() as c:
                    r = c.execute("SELECT detail_json FROM poster_upgrades WHERE series_id=?", (int(sid),)).fetchone()
                    if r:
                        d = json.loads(r["detail_json"])
                        d["synced"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        c.execute("UPDATE poster_upgrades SET detail_json=? WHERE series_id=?", (json.dumps(d), int(sid)))
        return (f"Jellyfin: refreshing {n_items} item(s)" + ("" if cleared else " (Shokofin cache not cleared: may take up to 2 h)")
                + (f"; {missing} series not found in Jellyfin" if missing else ""))
    except Exception as ex:
        return f"Jellyfin refresh failed ({str(ex)[:80]})"


def push_to_jellyfin(force=False):
    """Upgrades applied but not yet confirmed in Jellyfin: make sure Shoko has the file, then refresh them together."""
    _ensure_tables()
    with db.db_conn() as c:
        rows = [(r["series_id"], json.loads(r["detail_json"])) for r in c.execute(
            "SELECT series_id, detail_json FROM poster_upgrades WHERE status='applied'")]
    todo = []
    for sid, d in rows:
        if not force and (d.get("synced") or time.time() - (d.get("sync_missing") or 0) < 86400):
            continue
        a = d.get("applied") or {}
        try:
            if not a.get("upload") and not ensure_available(sid, a.get("key"), d.get("v6")):
                print(f"[WARN] Posters: series {sid}: Shoko couldn't download the chosen poster")
                continue
        except Exception as ex:
            print(f"[WARN] Posters: series {sid}: {str(ex)[:120]}")
            continue
        todo.append(sid)
    return sync_jellyfin(todo) if todo else ""


# -------------------------------------------------------------------------------------------- views
def rows(limit=2000):
    _ensure_tables()
    with db.db_conn() as c:
        out = [dict(r, detail=json.loads(r["detail_json"])) for r in c.execute(
            "SELECT series_id, name, status, detail_json, updated_at FROM poster_upgrades WHERE status IN ('candidate','applied') "
            "ORDER BY status='applied', name LIMIT ?", (int(limit),))]
    for r in out:
        r.pop("detail_json", None)
    return out


def summary():
    _ensure_tables()
    with db.db_conn() as c:
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) AS n FROM poster_upgrades GROUP BY status")}
    return {"last": last_result(), "counts": counts}


def image_for(sid, which, key=None):
    """Bytes for the side-by-side preview: 'ref' (AniDB) or 'cand' (best or chosen key). Fetched server-side so
    the Shoko API key never reaches the browser."""
    with db.db_conn() as c:
        r = c.execute("SELECT detail_json FROM poster_upgrades WHERE series_id=?", (int(sid),)).fetchone()
    if not r:
        return None
    d = json.loads(r["detail_json"])
    if which == "ref":
        url = (d.get("ref") or {}).get("probe")
    else:
        pool = [d.get("applied"), d.get("best")] + (d.get("alternatives") or []) + (d.get("unique_alts") or [])
        c = next((x for x in pool if x and (not key or x["key"] == key)), None)
        url = (c.get("preview") or c.get("probe")) if c else None
    return _fetch(url) if url else None
