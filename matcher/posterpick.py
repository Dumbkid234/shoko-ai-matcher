"""The best high-resolution poster for every entry, whatever artwork AniDB shows.

posters.py looks for the AniDB artwork in a larger copy. Where that leaves a small poster (or one with a title logo), this
picks other official artwork, for a whole show at once so that every season gets its own and none repeats.

Sites rarely say reliably which season a poster is for, so each candidate has to be proven to belong to the entry:
  1. it is listed under a season that is this entry's alone, and the entry is that one season (TMDB cuts Naruto into story arcs);
  2. it is a film's own, or the show's while the show has only this one TV entry;
  3. it shows the same picture as the entry's own cover on AniDB, AniList or Kitsu (they have one page per season),
     whatever season it is listed under.
And it is out when it shows the same picture as ANOTHER entry's own cover, or as a poster another entry already uses.
  4. it is on the TMDB page with this entry's name and year (tmdb_page.py), which Shoko's link often misses.
Pictures padded to poster shape and bare logos are out (imgsig.flaw).
Only proven posters are applied by themselves; a poster of the right show without proof is a suggestion to review.

What the lists prove, the eye checks (look.py): about one listed poster in six is another show's, one arc's, a disc cover or an
advert. Only the same picture as the entry's own cover needs no second look. Without the model's eye the rest are suggestions,
and with it a suggestion it finds wrong isn't made. A TMDB page Shoko only guessed proves nothing.

Among the proven ones: no title logo first, then the sites' votes, then resolution. Nothing under MIN_W x MIN_H counts.
"""
import json
import math
import os
import time

from . import config, db, http_pool, imgsig, look, posters, tmdb_page

MIN_W, MIN_H = 1000, 1400            # fanart.tv's posters are 1000x1426, TMDB's up to 2000x3000
SHARP_W, FULL_W = 1400, 2000
OWN_W = 640
SHOWN_LANGS = ("ja", "en")           # a title logo is only acceptable in these, and only when no clean poster exists


def _tmdb(path):
    key = os.environ.get("TMDB_API_KEY", "")
    if not key:
        return {}
    def _get():
        bearer = len(key) > 60
        url = f"https://api.themoviedb.org/3{path}" + ("" if bearer else ("&" if "?" in path else "?") + "api_key=" + key)
        try:
            return json.loads(http_pool.http_bytes("GET", url, headers={"Authorization": f"Bearer {key}"} if bearer else {}, timeout=20))
        except Exception as ex:
            if "404" in str(ex):
                return {}
            raise RuntimeError("TMDB: " + str(ex).replace(key, "***")[:120]) from None
    return config.ttl_cached(f"tmdb:{path}", 86400, _get)


def _tmdb_images(path, what, listed=None):
    out = []
    for p in _tmdb(path + "/images").get("posters") or []:
        f, w, h = p.get("file_path"), int(p.get("width") or 0), int(p.get("height") or 0)
        if f and str(f).lower().endswith((".jpg", ".jpeg", ".png")):
            out.append({"key": "tmdb:" + f, "source": "TMDB", "w": w, "h": h, "lang": p.get("iso_639_1"), "season": what, "listed": listed,
                        "votes": float(p.get("vote_average") or 0) * math.log1p(int(p.get("vote_count") or 0)),
                        "url": f"https://image.tmdb.org/t/p/original{f}", "probe": f"https://image.tmdb.org/t/p/w185{f}",
                        "preview": f"https://image.tmdb.org/t/p/w342{f}"})
    return out


def _fanart(kind, ident):
    """fanart.tv: 'tv' by TheTVDB id, 'movies' by TMDB id. Its seasons are TheTVDB's. Needs FANART_API_KEY."""
    key = os.environ.get("FANART_API_KEY", "")
    if not key or not ident:
        return []
    def _get():
        try:
            return json.loads(http_pool.http_bytes("GET", f"https://webservice.fanart.tv/v3/{kind}/{int(ident)}", headers={"api-key": key, "client-key": key}, timeout=20))
        except Exception as ex:
            if "404" not in str(ex):
                print("[WARN] Posters: fanart.tv: " + str(ex).replace(key, "***")[:100])
            return {}
    js, out = config.ttl_cached(f"fanart:{kind}:{int(ident)}", 86400, _get), []
    for field in ("movieposter", "tvposter", "seasonposter"):
        for p in js.get(field) or []:
            u, sn = str(p.get("url") or ""), str(p.get("season") or "")
            if not u.startswith("http"):
                continue
            lang = str(p.get("lang") or "")
            out.append({"key": "fanart:" + str(p.get("id")), "source": "fanart.tv", "w": 1000, "h": 1426, "lang": None if lang in ("", "00") else lang,
                        "season": f"fanart.tv season {sn}" if field == "seasonposter" else "fanart.tv", "listed": ("tvdb", int(sn)) if field == "seasonposter" and sn.isdigit() else None,
                        "votes": math.log1p(int(p.get("likes") or 0)), "url": u.replace("http://", "https://"),
                        "probe": u.replace("http://", "https://").replace("/fanart/", "/preview/"), "preview": u.replace("http://", "https://").replace("/fanart/", "/preview/")})
    return out


# ------------------------------------------------------------------------------------------------ whose is what
def owners(entries):
    """entries: [{sid, tv, seasons: {(site, number)}}] of one show -> {(site, season): sid} for the seasons that are one
    entry's alone. Split cours and sites that keep a whole show as 'Season 1' prove nothing."""
    who = {}
    for e in entries:
        for s in e["seasons"]:
            if s[1] > 0:
                who.setdefault(s, set()).add(e["sid"])
    return {s: next(iter(v)) for s, v in who.items() if len(v) == 1}


def same_picture(a, b):
    sim, det = imgsig.compare(a, b)
    return sim >= posters.REVIEW_SIM or (det.get("trim", 0) >= posters.TRIM_SAME and det.get("luma", 0) >= posters.TRIM_MIN_LUMA)


def proof(cand, sig, entry, entries, own, covers):
    """Why this poster is this entry's -> text, '' when nothing shows it, or None when it is another entry's."""
    for sid, sigs in covers.items():
        if sid != entry["sid"] and any(same_picture(sig, s) for s in sigs):
            return None
    if any(same_picture(sig, s) for s in covers.get(entry["sid"], [])):
        return "the same picture as its own cover"
    if cand.get("page"):           # found by name and year, not through Shoko's link
        kind, ident = cand["page"]
        if (kind, ident) not in entry.get("pages", ()):
            return None
        alone = sum((kind, ident) in e.get("pages", ()) for e in entries) == 1
        return "from its own TMDB page (same name, same year)" if alone and not cand.get("more_seasons") and int(cand.get("w") or 0) >= MIN_W else ""
    if entry.get("guess") and (cand.get("film") or cand.get("show") or str((cand.get("listed") or ("",))[0]).startswith("tmdb:")):
        return None                # Shoko only guessed that TMDB page: it may be another show's
    if cand.get("film"):
        return "the film's own" if cand["film"] == entry["sid"] else None
    if cand.get("tvdb") and entry.get("tvdb") and int(entry["tvdb"]) != cand["tvdb"]:
        return None                # a relative's show: Gundam 00's posters for Gundam Evolve
    if cand.get("listed"):
        o = own.get(cand["listed"])
        if o == entry["sid"]:
            site = cand["listed"][0]
            if sum(1 for x in entry["seasons"] if x[0] == site and x[1] > 0) > 1:
                return None        # the entry is several of the site's seasons: this is the poster of one arc of it
            return f"listed for {cand['season']}, which is only this entry"
        if o is not None or cand["listed"] not in entry["seasons"]:
            return None            # another entry's season
        return ""
    if entry["tv"] and cand.get("show"):   # of the site's show, not of the whole franchise: Naruto and Shippuden are two shows there
        mine = [e["sid"] for e in entries if e["tv"] and cand["show"] in e["shows"]]
        # Boruto has one stray season of TMDB's Naruto; the entry with season 1 and most of the seasons is that show
        n = {e["sid"]: {x[1] for x in e["seasons"] if x[0] == f"tmdb:{cand['show']}" and x[1] > 0} for e in entries if e["sid"] in mine}
        most = 1 in n.get(entry["sid"], ()) and all(len(v) * 2 <= len(n[entry["sid"]]) and 1 not in v for k, v in n.items() if k != entry["sid"])
        return "the show's, and this is its only TV entry" if mine == [entry["sid"]] or most else "" if entry["sid"] in mine else None
    if entry["tv"] and sum(1 for e in entries if e["tv"]) == 1:
        return "the show's, and this is its only TV entry"
    return "" if entry["tv"] else None


def order(c):
    """Best first: no title logo, not voted down, sharp (1400+ wide), then votes, then size."""
    lang = str(c.get("lang") or "").lower()
    clean = not posters.has_text(c)
    return (clean, not 0 < float(c.get("votes") or 0) < 1, int(c.get("w") or 0) >= SHARP_W, lang == "ja", round(c.get("votes") or 0, 1), min(int(c.get("w") or 0), FULL_W))


def big_enough(c):
    w, h = int(c.get("w") or 0), int(c.get("h") or 0)
    least = OWN_W if c.get("page") else MIN_W      # rare OVAs have nothing larger; the entry's own is worth showing
    return w >= least and h >= least * MIN_H // MIN_W and posters._poster_shaped(w, h) and (not posters.has_text(c) or str(c.get("lang")).lower() in SHOWN_LANGS)


# ------------------------------------------------------------------------------------------------ one show
def own_names(ani):
    """AniDB's names of an entry, the ones TMDB is most likely to have first -> [str]"""
    order_ = {"ja": 0, "x-jat": 1, "en": 2, "zh-Hans": 3, "x-zht": 4}
    ts = [t for t in ani.get("Titles") or [] if t.get("Language") in order_ and t.get("Type") in ("Main", "Official") and t.get("Name")]
    return [t["Name"] for t in sorted(ts, key=lambda t: order_[t["Language"]])]


def _entry(sid, aid, search=True):
    from . import animedb
    from .anidata import kometa_index
    ser = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}?includeDataFrom=AniDB", timeout=20) or {}
    ani, eps = ser.get("AniDB") or {}, int(((ser.get("Sizes") or {}).get("Total") or {}).get("Episodes") or 0)
    t = (ser.get("IDs") or {}).get("TMDB") or {}
    seasons = set()
    for s in http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/TMDB/Season", timeout=20) or []:
        if s.get("ShowID") and str(s.get("ID") or "").isdigit():
            seasons.add((f"tmdb:{int(s['ShowID'])}", int(s.get("SeasonNumber") or 0)))
    rec = kometa_index()["by_aid"].get(int(aid)) or {}
    if rec.get("tvdb_id") and rec.get("tvdb_season"):
        seasons.add(("tvdb", int(rec["tvdb_season"])))
    typ = str((animedb.by_id(anidb_id=int(aid)) or {}).get("type") or "").upper()
    cover = next((posters._probe_url(i) for i in posters.series_posters(sid) if i["source"].lower() == "anidb"), None)
    shows, films = [int(x) for x in t.get("Show") or []], [int(x) for x in t.get("Movie") or []]
    guess = bool(shows or films) and posters.guessed_link(sid)
    if guess:                      # Shoko only guessed that page: forget it and look for the right one
        shows, films, seasons = [], [], {x for x in seasons if not x[0].startswith("tmdb:")}
    names, pages = own_names(ani), []
    try:
        year = str(ani.get("AirDate") or "")[:4]
        pages = [p for p in tmdb_page.find(names, year, eps, _tmdb) if p[1] not in (shows if p[0] == "tv" else films)] if search and year else []
    except Exception as ex:
        print(f"[WARN] Posters: TMDB search for {ser.get('Name')}: {str(ex)[:100]}")
    called = next((x["Name"] for x in ani.get("Titles") or [] if x.get("Language") == "en" and x.get("Type") == "Official"), None) or (names or [None])[-1]
    return {"sid": int(sid), "aid": int(aid), "cover": cover, "name": called or ser.get("Name") or f"#{sid}", "pages": pages, "seasons": seasons, "tvdb": rec.get("tvdb_id"),
            "tv": typ in ("TV", "ONA") or (not typ and eps > 3),
            "shows": shows, "films": films, "guess": guess}


def _covers(e):
    """Fingerprints of the entry's own covers: AniDB, AniList, Kitsu."""
    urls = []
    try:
        urls += [posters._probe_url(i) for i in posters.series_posters(e["sid"]) if i["source"].lower() == "anidb"][:1]
    except Exception:
        pass
    al = posters._anilist_cover(e["aid"])
    urls += [al["probe"]] if al else []
    urls += [k["probe"] for k in posters._kitsu_cover(e["aid"])]
    out = []
    for u in urls:
        try:
            out.append(posters._sig(u))
        except Exception:
            pass
    return out


def candidates(entries):
    out = []
    for show in sorted({s for e in entries for s in e["shows"]}):
        out += [dict(c, show=show) for c in _tmdb_images(f"/tv/{show}", "TMDB, the show")]
        for site, n in sorted({s for e in entries for s in e["seasons"] if s[0] == f"tmdb:{show}" and s[1] > 0}):
            out += _tmdb_images(f"/tv/{show}/season/{n}", f"TMDB season {n}", (site, n))
    for e in entries:
        if len(e["films"]) == 1 and not e["shows"]:
            for c in _tmdb_images(f"/movie/{e['films'][0]}", "TMDB, the film") + _fanart("movies", e["films"][0]):
                out.append(dict(c, film=e["sid"], listed=None))
    for kind, ident in sorted({p for e in entries for p in e.get("pages", ())}):
        more = kind == "tv" and int(_tmdb(f"/tv/{ident}").get("number_of_seasons") or 1) > 1
        for c in _tmdb_images(f"/{kind}/{ident}", "its own TMDB page") + (_fanart("movies", ident) if kind == "movie" else []):
            out.append(dict(c, page=(kind, ident), more_seasons=more, listed=None))
    for t in sorted({int(e["tvdb"]) for e in entries if e["tvdb"] and e["tv"]}):
        out += [dict(c, tvdb=t) for c in _fanart("tv", t)]
    seen, uniq = {}, []
    for c in out:
        if not big_enough(c):
            continue
        k = c["key"]
        if k not in seen:
            seen[k] = c
            uniq.append(c)
        elif c.get("listed") and not seen[k].get("listed"):
            seen[k].update(listed=c["listed"], season=c["season"])   # known as a season's is worth more than as the show's
    return uniq


LOOKS = 5              # candidates looked at per entry before it is left as it is


def poor_cover(sig):
    """The entry's cover is no poster (a wide screenshot, a square) or tiny: only then is a picture without proof worth offering"""
    w, h = int(sig.get("w") or 0), int(sig.get("h") or 0)
    return not w or not h or not 0.55 <= w / h <= 0.8 or w < 260


def writing_on(c, e):
    """The model read words on a poster its site lists as clean -> bool"""
    from . import look as _l
    r = _l.remembered(c["key"], e["aid"])
    return bool(r) and r.get("mark") not in (None, "none")


def seen_good(c, e, why, left):
    """The eye's opinion on a candidate. -> True, False, or None when it can't look (or has looked often enough)"""
    if why.startswith("the same picture"):
        return True
    if not e.get("cover"):
        return None
    if left.get(e["sid"], LOOKS) <= 0:
        return False
    left[e["sid"]] = left.get(e["sid"], LOOKS) - 1
    part = len({s for s in e["seasons"] if s[1] > 1}) > 0
    r = look.judge(c["key"], e["cover"], c.get("preview") if "tmdb.org" in str(c.get("preview")) else c["url"], e["name"], e["aid"], part)
    return None if r is None else look.passes(r, part, e["name"])


def pick_show(entries, wanted, shown, per_entry=60):
    """The best poster for each wanted entry of one show. shown: {sid: [(what, fingerprint)]} the posters in use.
    -> {sid: {"best": candidate, "why": proof, "certain": bool, "alternatives": [...]}}"""
    own, covers = owners(entries), {e["sid"]: _covers(e) for e in entries}
    cands = sorted(candidates(entries), key=order, reverse=True)
    pairs, sigs = [], {}
    mine = {e["sid"]: [c for c in cands if not (c.get("film") and c["film"] != e["sid"]) and not (c.get("listed") and own.get(c["listed"], e["sid"]) != e["sid"])][:per_entry]
            for e in entries if e["sid"] in wanted}
    posters.fetch_sigs([c["probe"] for cs in mine.values() for c in cs])
    for e in entries:
        for c in mine.get(e["sid"], []):
            try:
                sg = sigs.get(c["key"]) or sigs.setdefault(c["key"], posters._sig(c["probe"]))
            except Exception:
                continue
            why = proof(c, sg, e, entries, own, covers)
            if why is None or imgsig.flaw(sg):
                continue
            pairs.append((bool(why), order(c), e["sid"], c, why))
    pairs.sort(key=lambda p: (p[0], p[1]), reverse=True)
    out, used, left, by = {}, {sid: list(v) for sid, v in shown.items()}, {}, {e["sid"]: e for e in entries}
    poor = {sid: not covers.get(sid) or poor_cover(covers[sid][0]) for sid in by}
    written = {}                       # {sid: [(candidate, why)]}: good, but with words on them: used when nothing clean turns up
    for certain, _, sid, c, why in pairs:
        have = out.get(sid)
        if not certain and not c.get("page") and not poor[sid]:
            continue                   # what you have is a poster of this entry; the other may be of another season
        if have and (len(have["alternatives"]) >= 3 or c["key"] == have["best"]["key"]):
            continue
        others = {k: v for k, v in used.items() if k != sid}
        if posters._repeats(sigs[c["key"]], others) or c["key"] in by[sid].get("rejected", ()):
            continue
        if not have and certain:
            good = seen_good(c, by[sid], why, left)
            if good is False:
                continue
            certain = good is True
            if certain and not posters.has_text(c) and writing_on(c, by[sid]):
                written.setdefault(sid, []).append((dict(c, lang="ja"), why))
                continue
        elif not have:                 # a suggestion is looked at too: other shows' posters waste your time
            e = by[sid]
            if left.get(sid, LOOKS) <= 0:
                continue
            left[sid] = left.get(sid, LOOKS) - 1
            if posters.looks_right(sid, e.get("aid"), e.get("name") or "", e.get("cover"), c, any(s[1] > 1 for s in e["seasons"])) is False:
                continue
        item = dict(c, alt=True, certain=certain, why=why, sim=None, text=posters.has_text(c), upload=True, v6=True, available=True)
        if have:
            have["alternatives"].append(item)
            continue
        out[sid] = {"best": item, "why": why, "certain": certain, "alternatives": []}
        used[sid] = [("the new poster", sigs[c["key"]])]
    for sid, cs in written.items():
        have = out.get(sid)
        items = [dict(c, alt=True, certain=True, why=why, sim=None, text=True, upload=True, v6=True, available=True) for c, why in sorted(cs, key=lambda x: order(x[0]), reverse=True)]
        if not have:
            out[sid] = {"best": items[0], "why": items[0]["why"], "certain": True, "alternatives": items[1:4]}
        elif not have["certain"] or order(items[0]) > order(have["best"]):
            out[sid] = {"best": items[0], "why": items[0]["why"], "certain": True, "alternatives": ([have["best"]] + have["alternatives"] + items[1:])[:4]}
        else:
            have["alternatives"] = (have["alternatives"] + items)[:4]
    return out


# ------------------------------------------------------------------------------------------------ the library
def _needs(r):
    """This entry's poster is small, or carries a title logo. A poster you picked, or a suggestion you dismissed, stays."""
    d = json.loads(r["detail_json"] or "{}")
    if r["status"] == "applied":
        a = d.get("applied") or {}
        return int(a.get("w") or 0) < MIN_W or (posters.has_text(a) and not a.get("alt"))
    return r["status"] in ("candidate", "none", "error")


PREVIEW = 30                          # suggestions prepared for you to look at before the picker applies anything
PER_RUN = 600
TURN_MIN = 20              # minutes at a time, then other waiting jobs get their turn


def keep_first(b, g):
    """The suggestion posters.py made stays ahead of the picker's: it is the entry's own (its Kitsu or AniList page, its film) while
    the new one is unproven, or it is clean and the new one is smaller or carries a title. -> bool"""
    new = g["best"]
    if not b.get("alt") or not b.get("key") or b.get("why"):      # 'why' is the picker's own from an earlier run
        return False
    if not g["certain"] and not new.get("page"):
        return True
    return b.get("text") is False and int(b.get("w") or 0) >= int(new.get("w") or 0)


def mode():
    """'preview': nothing is applied until you start it on the Posters tab; 'on': proven posters are applied."""
    return db.get_setting("poster_pick", "preview")


def job():
    if mode() == "on":
        return run(PER_RUN, minutes=TURN_MIN)
    if db.get_setting("poster_pick_previewed2", "") == "1":
        return True, "Posters: the new posters wait for your start on the Posters tab"
    posters._ensure_tables()
    with db.db_conn() as c:
        ids = [r["series_id"] for r in c.execute("SELECT series_id FROM poster_upgrades WHERE status IN ('none','candidate') ORDER BY (series_id * 7919) % 1009")]
    out = run(10 * PREVIEW, only=ids, hold=True)
    db.set_setting("poster_pick_previewed2", "1")
    return out


def start():
    db.set_setting("poster_pick", "on")
    return run(PER_RUN, minutes=TURN_MIN)


def take_down(sid, d, key):
    """A poster this picker applied turned out wrong: back to the entry's own cover, never that one again"""
    posters._clear_preferred(sid, True)
    d["rejected"] = sorted(set(d.get("rejected") or []) | {key})
    for k in ("applied", "synced", "sync_missing", "looked"):
        d.pop(k, None)
    d["picked_at"] = 0
    with db.db_conn() as c:
        c.execute("UPDATE poster_upgrades SET status='none', detail_json=?, updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (json.dumps(d), int(sid)))


def recheck(aids, until):
    """Posters this picker applied on the lists' word alone, before it could see: looked at now. -> how many were taken down"""
    if not look.available():
        return 0
    with db.db_conn() as c:
        todo = [(int(r["series_id"]), r["name"], json.loads(r["detail_json"] or "{}")) for r in c.execute("SELECT * FROM poster_upgrades WHERE status='applied'")]
    down = []
    for sid, name, d in todo:
        a = d.get("applied") or {}
        if not d.get("auto") or d.get("looked") or not a.get("why") or a["why"].startswith("the same picture") or sid not in aids or time.time() > until:
            continue
        config.set_state(progress=f"Posters: looking at the poster of {name}")
        e = _entry(sid, aids[sid])
        good = seen_good(a, e, a["why"], {})
        if good is None:
            continue
        if good:
            with db.db_conn() as c:
                c.execute("UPDATE poster_upgrades SET detail_json=? WHERE series_id=?", (json.dumps(dict(d, looked=1)), sid))
        else:
            take_down(sid, d, a["key"])
            down.append(sid)
            config.diag_log("POSTERS", f"'{name}': the poster listed for it isn't a good one ({a.get('season')}), taken down")
    if down:
        posters.sync_jellyfin(down, mark=False)
    return len(down)


def run(limit=400, only=None, dry=False, hold=False, minutes=0):
    """Pick posters for up to `limit` entries, whole shows at a time. -> (ok, message) or, dry, the picks"""
    posters._ensure_tables()
    from .anidata import shoko_list_all
    aids, names = {}, {}
    for s in shoko_list_all("/api/v3/Series"):
        ids = s.get("IDs") or {}
        if ids.get("ID") and ids.get("AniDB"):
            aids[int(ids["ID"])], names[int(ids["ID"])] = int(ids["AniDB"]), s.get("Name")
    now = int(time.time())
    with db.db_conn() as c:
        rows = {int(r["series_id"]): dict(r) for r in c.execute("SELECT * FROM poster_upgrades")}
    def due(sid):
        r = rows.get(sid)
        if not r or not _needs(r):
            return False
        return dry or hold or now - int(json.loads(r["detail_json"] or "{}").get("picked_at") or 0) > posters.RECHECK_DAYS * 86400
    todo = [s for s in (only or sorted(aids)) if s in aids and due(s)]
    if not only:   # those whose poster was taken down first
        todo.sort(key=lambda s: not json.loads(rows[s]["detail_json"] or "{}").get("rejected"))
    done, picks, n, errors = set(), {}, 0, 0
    began = time.time()
    if minutes and not dry:
        recheck(aids, began + minutes * 30)   # half of the turn at most
    for sid in todo:
        if sid in done or n >= limit or (minutes and time.time() - began > minutes * 60) or (hold and len(picks) >= PREVIEW):
            continue
        fam = [x for x in [sid] + posters._family_of(sid) if x in aids][:40]
        wanted = {x for x in fam if due(x)}
        if hold:
            wanted = set(sorted(wanted)[:3])       # a preview shows many different series
        done |= wanted
        n += len(wanted)
        config.set_state(progress=f"Posters: best poster for {names.get(sid)} ({n}/{len(todo)})")
        try:
            entries = [dict(_entry(x, aids[x], search=x in wanted), rejected=set(json.loads(rows[x]["detail_json"] or "{}").get("rejected") or []) if x in rows else set()) for x in fam]
            shown = posters._shown_by([x for x in fam if x not in wanted], pending=False)
            got = pick_show(entries, wanted, shown)
        except Exception as ex:
            errors += 1
            print(f"[WARN] Posters: {names.get(sid)}: {str(ex)[:140]}")
            continue
        for x in wanted:
            g = got.get(x)
            r, d = rows[x], json.loads(rows[x]["detail_json"] or "{}")
            old = d.get("applied") if r["status"] == "applied" else None
            if g and old and int(old.get("w") or 0) >= MIN_W and (g["best"]["text"] or not g["certain"] or g["best"]["w"] < min(SHARP_W, int(old["w"]))):
                g = None                   # large already: only a proven clean one that is sharp too is better
            if g:
                picks[x] = dict(g, name=names.get(x), old=(old or d.get("ref") or {}))
            if dry:
                continue
            d["picked_at"] = 0 if hold else now     # a preview is looked at again by the real run
            b = d.get("best") or {}
            if g and r["status"] == "candidate" and keep_first(b, g):
                d["alternatives"] = ((d.get("alternatives") or []) + [g["best"]])[:4]
                g = None
                picks.pop(x, None)
            if g and r["status"] != "applied":
                keep = [a for a in [d.get("best")] + (d.get("alternatives") or []) if a and not a.get("alt")]
                d.update(best=g["best"], alternatives=(g["alternatives"] + keep)[:4], unique_alts=[], v6=True)
            elif g:
                d.update(alternatives=[g["best"]] + g["alternatives"], v6=True)
            with db.db_conn() as c:
                c.execute("UPDATE poster_upgrades SET detail_json=?, status=?, updated_at=CURRENT_TIMESTAMP WHERE series_id=?",
                          (json.dumps(d), "candidate" if g and r["status"] != "applied" else r["status"], x))
            if g and g["certain"] and not hold and db.get_setting("poster_auto", "true").lower() != "false":
                try:
                    ok, msg = posters.apply(x, auto=True, key=g["best"]["key"], sync=False)
                    picks[x]["applied"] = ok
                    if not ok:
                        print(f"[POSTERS] {names.get(x)}: {msg}")
                except Exception as ex:
                    errors += 1
                    print(f"[WARN] Posters: {names.get(x)}: {str(ex)[:140]}")
    if dry:
        return picks
    applied = sum(1 for p in picks.values() if p.get("applied"))
    jf = posters.push_to_jellyfin()
    msg = (f"Posters: best poster looked for in {n} entries: {applied} applied, {len(picks) - applied} to review, {n - len(picks)} without a large one of their own"
           + (f", {errors} error(s)" if errors else "") + (f"; {len(todo) - n} more next run" if len(todo) > n else "") + (f". {jf}" if jf else ""))
    config.diag_log("POSTERS", msg)
    if minutes and len(todo) > n > 0:   # the rest after whatever else is waiting: searches and checks aren't held up for hours
        from . import jobs
        jobs.submit("poster_pick", "Best poster for every season and film", job)
    return True, msg
