"""Release Hunter: finds releases for monitored episodes and movies that Sonarr/Radarr couldn't, via Prowlarr.

Sonarr searches anime by English title and SxxEyy, while most anime releases are named in romaji with absolute
episode numbers or come as batches, so some monitored episodes are never found. The hunter searches Prowlarr by the
AniDB title (and the Sonarr/Radarr title), keeps only results that
  1. name this show (the same release-title check as the grab guard),
  2. carry the wanted episode (SxxEyy, absolute number, or a pack of its season), and
  3. Sonarr/Radarr itself maps to exactly the wanted episode or movie (/api/v3/parse, a dry run),
and pushes the best ones (SeaDex picks first) to Sonarr/Radarr's release push. Sonarr/Radarr then decide with your
own quality profile and custom formats (Recyclarr / TRaSH): a pushed release that doesn't fit is simply rejected.
Indexer API limits are respected with a search budget per run and a growing cooldown per item.
"""
import calendar
import difflib
import contextlib
import unicodedata
import json
import os
import shutil
import re as _re
import time
import urllib.parse

from . import arrs, audit, clients, config, db, http_pool, llm_agent, mappings, ova, parser, telemetry

SEARCH_BUDGET = 150           # Prowlarr searches per run (each one queries every enabled indexer)
MOVIE_SHARE = 0.25            # of them kept for Radarr: with 2,000 episodes missing the shows used all of them every run,
                              # and not one of 119 missing films had ever been searched
MIN_HOURS_BETWEEN_RUNS = 4
PUSH_TRIES = 3                # releases offered per wanted item, best first, until one is accepted
MAX_PUSHES = 40               # releases sent per run at most
_DAY = 86400


def _ensure_table():
    with db.db_conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS hunt_log (
            item_key TEXT PRIMARY KEY, label TEXT, last_hunt INTEGER, misses INTEGER DEFAULT 0,
            pushed_title TEXT, pushed_at INTEGER, result TEXT)""")


def _prowlarr_search(query, movie=False):
    """Prowlarr's results for one search. The same words are asked by several passes of one run: remembered for 20 minutes."""
    key = f"prowlarr:{int(movie)}:{' '.join(str(query).lower().split())}"
    return list(config.ttl_cached(key, 1200, lambda: _prowlarr_ask(query, movie)))


def _plain_query(query):
    """'Gundam GQuuuuuuX -Beginning-' tells most indexers to leave 'Beginning' out, and '~', '!', ':' or '…' at a word's edge
    finds nothing on others. Inside a word they stay ('Re:Zero', "I'll")."""
    return " ".join(_re.sub(r"(?<!\w)[^\w\s]+|[^\w\s]+(?!\w)", " ", str(query)).split())


def _prowlarr_ask(query, movie=False):
    plain = _plain_query(query)
    bare = "".join(c for c in unicodedata.normalize("NFKD", plain) if not unicodedata.combining(c)) if _re.search(r"[a-z]", plain, _re.I) else plain
    if bare != plain:   # 'Pokémon' finds nothing on usenet, 'Pokemon' does; 'Möbius' is written both ways
        got = _ask_prowlarr(bare, movie)
        have = {r.get("title") for r in got}
        return got + [r for r in _ask_prowlarr(plain, movie) if r.get("title") not in have]
    return (_ask_prowlarr(plain, movie) if plain else []) or (_ask_prowlarr(query, movie) if plain != query else [])


def _ask_prowlarr(query, movie=False):
    cats = ["2000", "5070"] if movie else ["5000", "5070"]   # anime trackers file films under anime
    qs = urllib.parse.urlencode([("query", query), ("type", "search"), ("limit", "1000")] + [("categories", c) for c in cats])
    res = http_pool.http_json("GET", f"{config.PROWLARR_URL}/api/v1/search?{qs}", headers={"X-Api-Key": config.PROWLARR_KEY}, timeout=120)
    return [r for r in res if not _RE_UPSCALE.search(r.get("title") or "")] if isinstance(res, list) else []


# '[EG] Gundam SEED 50 BD [HEVC.DualAudio.AI-Upscale]' is '720p', so Sonarr took it as an upgrade over a real 480i remux
_RE_UPSCALE = _re.compile(r"\bAI[\s._-]*(?:enhanced|upscaled?|upscaling|remaster(?:ed)?)|\bupscaled?\b|\bwaifu2x\b", _re.I)


class _Names(set):
    """Release names, the same whatever stands between their words: one broken upload is listed as 'Mob Psycho 100 Reigen -
    The Miracle...' and as 'Mob.Psycho.100.Reigen-The.Miracle...', and was sent four times."""
    @staticmethod
    def _key(t):
        return _re.sub(r"[\W_]+", "", arrs.bare_release(t).lower())

    def __contains__(self, t):
        k = self._key(t)
        return bool(k) and (any(self._key(x) == k for x in self) or _family(t) in getattr(self, "families", ()))


def _family(t):
    """A release name without its numbers: 'WingmanR.S01E33-2B1C' and 'WingmanR.S01E38-2B1C' are one uploader's set."""
    return " ".join(_re.sub(r"\d+", "#", arrs.bare_release(t).lower()).replace("_", " ").replace(".", " ").split())


def raw_families():
    return set(json.loads(db.get_setting("raw_families", "[]") or "[]"))


def learn_raw(titles):
    """Releases that turned out to have no subtitles at all: no episode of the same set is taken again, by any search.
    (16 Wingman and 11 Kinnikuman files were deleted for it.) -> families known"""
    fam = raw_families() | {_family(t) for t in titles if _re.search(r"[a-z]{3}", _family(t))}
    db.set_setting("raw_families", json.dumps(sorted(fam)))
    return fam


def _sent_and_failed(key):
    """The release sent last for this item, under its own name, when its download failed: Sonarr's blocklist knows only
    the clean name it was sent under and takes it again ('Repair failed, 957 blocks short', twice in 4 hours). All of
    the last 60 days are remembered: with only the last one, two broken releases took turns. -> set"""
    now = int(time.time())
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS hunt_failed (item_key TEXT, title TEXT, at INTEGER NOT NULL, PRIMARY KEY (item_key, title))")
        r = c.execute("SELECT pushed_title, pushed_at FROM hunt_log WHERE item_key=?", (key,)).fetchone()
    if r and r["pushed_title"] and r["pushed_at"] and _failed_since(key, int(r["pushed_at"])):
        names = set(arrs.sent_names(r["pushed_title"]))
        with db.db_conn() as c:
            c.executemany("INSERT OR IGNORE INTO hunt_failed VALUES (?,?,?)", [(key, t, now) for t in names])
    with db.db_conn() as c:
        names = _Names(x[0] for x in c.execute("SELECT title FROM hunt_failed WHERE item_key=? AND at > ?", (key, now - 60 * _DAY)))
    names.families = raw_families()
    return names


def _failed_since(key, since):
    """Sonarr or Radarr logged a failed download for this item after we sent one. -> bool"""
    m = _re.match(r"(sonarr:ep|radarr:movie):(\d+)$", key or "")
    if not m:
        return False
    try:
        if m.group(1) == "sonarr:ep":
            h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?episodeId={int(m.group(2))}&pageSize=20", timeout=30) or {}
        else:
            h = http_pool.arr_req("radarr", "GET", f"/api/v3/history/movie?movieId={int(m.group(2))}", timeout=30) or []
    except Exception:
        return False
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
    return any(x.get("eventType") == "downloadFailed" and str(x.get("date") or "") >= cut
               for x in (h.get("records", []) if isinstance(h, dict) else h))


GONE_AFTER_H = 12


def _gone(key, r, now):
    """Sent more than GONE_AFTER_H hours ago, no longer in the queue and still no file (the caller checked both): it isn't
    coming. The name is remembered like a failed one, so the next search takes another release. -> bool"""
    # a pack that is done and didn't hold it: '[Unofficial-Batch][HorribleSubs] Ace of Diamond [720p][MKV]' had 12 of its 75 episodes
    wait = min(GONE_AFTER_H, 2) if _re.match(r"covered by|any version", str(r["result"] or "")) else GONE_AFTER_H
    if not r["pushed_title"] or not r["pushed_at"] or now - int(r["pushed_at"]) < wait * 3600:
        return False
    if not str(r["result"] or "").startswith("covered by"):   # a pack sent for another episode isn't this one's failure
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS hunt_failed (item_key TEXT, title TEXT, at INTEGER NOT NULL, PRIMARY KEY (item_key, title))")
            c.executemany("INSERT OR IGNORE INTO hunt_failed VALUES (?,?,?)",
                          [(key, t, now) for t in set(arrs.sent_names(r["pushed_title"]))])
    return True


def _log_rows():
    """The whole hunt log at once, for looking up thousands of items. -> {item key: row}"""
    with db.db_conn() as c:
        return {r["item_key"]: r for r in c.execute("SELECT * FROM hunt_log")}


def _due(key, now, missing=False, rows=None):
    """missing: the item has no file and nothing of it is in the queue. rows: the log, when it was read already"""
    if rows is not None:
        r = rows.get(key)
    else:
        with db.db_conn() as c:
            r = c.execute("SELECT * FROM hunt_log WHERE item_key=?", (key,)).fetchone()
    if not r:
        return True
    if str(r["result"] or "").startswith("deferred:"):
        return True   # waited only for room in a run's download budget: next run
    if r["pushed_at"] and now - int(r["pushed_at"]) < 3 * _DAY:
        # waiting for what was sent, unless the download failed (incomplete on usenet: 'Repair failed, not enough
        # repair blocks'); Sonarr blocklisted that copy, so another can be looked for now
        return _failed_since(key, int(r["pushed_at"])) or (missing and _gone(key, r, now))
    return now - int(r["last_hunt"] or 0) >= _DAY * (2 ** min(int(r["misses"] or 0), 3))


def _log(key, label, now, pushed=None, result="", miss=True):
    with db.db_conn() as c:
        c.execute("INSERT INTO hunt_log (item_key, label, last_hunt, misses, pushed_title, pushed_at, result) VALUES (?,?,?,?,?,?,?) "
                  "ON CONFLICT(item_key) DO UPDATE SET label=excluded.label, last_hunt=excluded.last_hunt, "
                  "misses=CASE WHEN excluded.pushed_title IS NOT NULL THEN 0 WHEN " + ("1" if miss else "0") + " THEN hunt_log.misses + 1 ELSE hunt_log.misses END, "
                  "pushed_title=COALESCE(excluded.pushed_title, hunt_log.pushed_title), pushed_at=COALESCE(excluded.pushed_at, hunt_log.pushed_at), "
                  "result=excluded.result",
                  (key, label, now, 0 if pushed else 1, pushed, now if pushed else None, result))


def _seadex_groups(tvdb_id=None, tmdb_id=None, movie=False):
    try:
        mappings.MAPPINGS.refresh_if_needed()
        aids = mappings.MAPPINGS.lookup(tvdb_id=tvdb_id, tmdb_id=tmdb_id, media_type="movie" if movie else "show")
        out = {}
        for aid in aids[:3]:
            al = mappings.MAPPINGS.anidb_to_anilist(aid)
            for g in clients.seadex_lookup(al) if al else []:
                out[g["group"].lower()] = max(out.get(g["group"].lower(), 0), 2 if g["best"] else 1)
        return out
    except Exception:
        return {}


_RE_DUAL = _re.compile(r"dual[\s._-]*audio|\bdual\b|multi[\s._-]*audio|\bEng(?:lish)?[\s._+&/-]+(?:Jap|Jpn|JP)|\b(?:Jap|Jpn|JP)[\s._+&/-]+Eng", _re.I)


def _rank(r, seadex):
    """Best first: SeaDex Best, SeaDex Alt, then an English dub, then usenet (no seeding), seeders, newest.
    Sonarr/Radarr still judge each one against the profile; this only decides which is offered first."""
    title = r.get("title") or ""
    grp = (parser.parse_anime_filename(title).get("group") or "").lower()
    # resolution before the newest post: '[NanDesuKa] Given Uragawa no Sonzai - 480p' was sent over its 1080p twin
    # because it was posted a minute later (no resolution in the name: ranked between 480p and 720p)
    m = _re.search(r"(2160|1080|720|576|480|360)p", title, _re.I)
    res = min(int(m.group(1)), 1080) if m else 600
    return (seadex.get(grp, 0), bool(_RE_DUAL.search(title)), res, r.get("protocol") == "usenet", int(r.get("seeders") or 0), str(r.get("publishDate") or ""))


def _queries(names):
    out, seen = [], set()
    for n in names:
        k = parser.norm_title(n)
        if n and k and k not in seen:
            seen.add(k)
            out.append(n)
    return out[:2]


def _main_titles(tvdb_id=None, tmdb_id=None, movie=False):
    """AniDB main (romaji) titles for the item, from Shoko: the TV entry (most episodes) first for a series."""
    found = []
    try:
        aids = mappings.MAPPINGS.lookup(tvdb_id=tvdb_id, tmdb_id=tmdb_id, media_type="movie" if movie else "show")
        for aid in aids[:4]:
            try:
                a = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}", timeout=10)
            except Exception:
                continue
            if a.get("Title"):
                tv = str(a.get("Type") or "").lower() in ("tv", "tvseries", "web")
                rank = 0 if movie else (not tv, -int(a.get("EpisodeCount") or 0))
                found.append((rank, a["Title"]))
                # Shoko shows the title in your language; releases carry the Japanese one: nothing is posted as 'Cute Executive
                # Officer' or 'Samurai Harem', all of it as 'Youjo Shachou' and 'Asu no Yoichi!'
                found += [(rank, t["Name"]) for t in a.get("Titles") or [] if str(t.get("Type") or "").lower() == "main" and t.get("Name") and t["Name"] != a["Title"]]
    except Exception:
        pass
    return [t for _, t in sorted(found, key=lambda x: x[0])]


def _short_title(title):
    """'Area 88 Act II: The Requirements of Wolves' -> 'Area 88 Act II'; plain words, for a broader search."""
    head = _re.split(r"\s*[:\-–—]\s+", title or "", maxsplit=1)[0]
    head = _re.sub(r"[^\w\s]", " ", head)
    head = _re.sub(r"\s+", " ", head).strip()
    return head if len(head.split()) >= 2 and head.lower() != (title or "").lower() else ""


def _arr_indexer(arr, prowlarr_name):
    """The Sonarr/Radarr indexer Prowlarr synced for this one ('Nyaa.si (Prowlarr)'): with its real name and id,
    Sonarr/Radarr apply that indexer's settings (magnet handling, seed ratio, tags). -> (name, id)"""
    lst = config.ttl_cached(f"arr_indexers:{arr}", 600, lambda: http_pool.arr_req(arr, "GET", "/api/v3/indexer", timeout=30) or [])
    pn = (prowlarr_name or "").strip().lower()
    for i in lst:
        n = str(i.get("name") or "")
        if n.lower() == f"{pn} (prowlarr)" or n.lower() == pn:
            return n, i.get("id")
    return (prowlarr_name or "Prowlarr"), None


def _push(arr, release, extra):
    iname, iid = _arr_indexer(arr, release.get("indexer"))
    body = {"title": release.get("title"), "downloadUrl": release.get("downloadUrl"), "magnetUrl": release.get("magnetUrl"),
            "protocol": release.get("protocol"), "publishDate": release.get("publishDate"), "size": release.get("size"),
            "seeders": release.get("seeders"), "leechers": release.get("leechers"), "infoHash": release.get("infoHash"),
            "guid": release.get("guid"), "indexer": iname, "indexerId": iid, **extra}
    if body.get("magnetUrl") and not str(body["magnetUrl"]).startswith("magnet:"):
        # Prowlarr's own http link in the magnet field: Sonarr/Radarr accept the release and then fail with 'Failed to
        # parse magnetlink', so it was logged as sent and never downloaded. As a download link the same address works
        body["downloadUrl"] = body.get("downloadUrl") or body["magnetUrl"]
        body["magnetUrl"] = None
    if body.get("imdbId") is not None:
        # Radarr's release takes the IMDb id as a number: 'tt1234567' made it answer HTTP 400 to every single film
        digits = _re.sub(r"\D", "", str(body["imdbId"]))
        body["imdbId"] = int(digits) if digits else None
    try:
        res = http_pool.arr_req(arr, "POST", "/api/v3/release/push", payload={k: v for k, v in body.items() if v is not None}, timeout=60)
    except Exception as ex:   # one refused release must not end the run for every title after it
        print(f"[WARN] {arr} did not take '{str(release.get('title'))[:80]}': {telemetry.redact(ex)[:200]}")
        return False, [f"{arr} error: {telemetry.redact(ex)[:120]}"], {}
    res = res[0] if isinstance(res, list) and res else (res or {})
    rej = res.get("rejections") or []
    rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in rej]
    return (not res.get("rejected") and not rej), rej, res


FALLBACK_AFTER_DAYS = 14      # a missing item must have been out this long before a below-minimum release is taken
_RE_CF_MIN = _re.compile(r"custom formats?.*?(?:have )?score (-?\d+).*?below .*?minimum", _re.I)


def _fallback_score(rej, res):
    """When the ONLY reason Sonarr/Radarr refused a release is the profile's minimum custom-format score, and the
    score isn't negative (no raws, obfuscated or other penalised formats): its score; else None."""
    if not rej:
        return None
    scores = []
    for r in rej:
        m = _RE_CF_MIN.search(r or "")
        if not m:
            return None   # refused for anything else (quality not wanted, size, language, blocklist): never forced
        scores.append(int(m.group(1)))
    sc = res.get("customFormatScore")
    sc = int(sc) if isinstance(sc, (int, float)) else min(scores)
    return sc if sc >= 0 else None


def _only_score_or_quality(rej, res):
    """Refused for nothing but the minimum score (not below 0: no raws, AV1 or other penalised formats) or a quality the
    profile doesn't list ('Unknown', DVD). -> bool"""
    score = (res or {}).get("customFormatScore")
    if not rej or (isinstance(score, (int, float)) and score < 0):
        return False
    for r in rej:
        m = _RE_CF_MIN.search(r or "")
        if not (m and int(m.group(1)) >= 0) and not _re.search(r"^\S.{0,40} is not wanted in profile$", r or "", _re.I):
            return False
    return True


_GATED = {}


def _language_gated(arr, profile_id):
    """A profile whose minimum custom-format score can only be reached through an audio-language format ('Dubs Only',
    'Dual Audio' worth 5000 against a 5000 minimum) asks for that language, not for a better release: nothing below
    its minimum is ever taken as 'next best' (a Japanese-only release for a dub-only show). -> bool"""
    key = (arr, int(profile_id or 0))
    if key not in _GATED:
        gated = False
        try:
            p = http_pool.arr_req(arr, "GET", f"/api/v3/qualityprofile/{int(profile_id)}", timeout=30) or {}
            need = int(p.get("minFormatScore") or 0)
            if need > 0:
                # gated only when nothing BUT a language format reaches the minimum: 'Remux-1080p - Anime' needs 100,
                # which 'Anime BD Tier 01' (1400) reaches on its own, so it asks for a better release, not a language
                # (treating it as gated kept every next-best fallback off for the main profile)
                is_lang = lambda n: bool(_re.search(r"\bdub|dual|donghua|ja\s*\+\s*zh|language", n, _re.I))
                items = [(str(f.get("name") or ""), int(f.get("score") or 0)) for f in p.get("formatItems") or []]
                lang = [sc for n, sc in items if is_lang(n)]
                other = [sc for n, sc in items if not is_lang(n)]
                gated = bool(lang) and max(lang) >= need and max(other or [0]) < need
        except Exception:
            gated = False
        _GATED[key] = gated
    return _GATED[key]


FALLBACK_SEARCHES = 24        # Sonarr/Radarr interactive searches per run for next-best releases (each hits every indexer)


_RE_OVERRIDABLE = _re.compile(r"unable to identify|unknown series|not in the series|wrong season|custom formats?.*below|"
                              r"is smaller than minimum|episode wasn't|not wanted in season|unknown episode", _re.I)


def _numbered_arc_episode(t, ep):
    """'... Hashira Geiko Hen - 02' for the special 'Hashira Geiko-hen': a numbered episode, not the special. -> bool"""
    return bool(_RE_EP_DASH.search(t or "")) and not _RE_S00.search(t or "") and not _re.search(r"\d", ep.get("title") or "")


def _minutes(run_time):
    """Sonarr's mediaInfo runTime '1:43:20' / '23:40' -> minutes, 0 when unknown"""
    try:
        n = [int(float(x)) for x in str(run_time or "").split(":")]
        return sum(v * m for v, m in zip(reversed(n), (1 / 60, 1, 60))) if len(n) >= 2 else 0
    except ValueError:
        return 0


def undo_numbered_specials(days=30):
    """The Hunter's own mistake to undo: a TV arc's numbered episode it once grabbed for the film-length special named
    like the arc ('Hashira Geiko Hen - 02', 24 min, in Demon Slayer S00E15, the 103-min compilation). Shoko may not
    know the file's hash (a 4K release AniDB has no entry for), so the hash audit never sees it. Both must say so: the
    release's own name, and a file under 60% of the special's length. Removed, blocklisted, the slot searched again;
    never one of your own files. -> number removed"""
    if not config.ANIME_SONARR_URL:
        return 0
    _ensure_table()
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT item_key, pushed_title, pushed_at FROM hunt_log WHERE item_key LIKE 'sonarr:ep:%' AND pushed_at > ? "
                                           "AND result LIKE 'a special Sonarr couldn%'", (int(time.time()) - days * _DAY,))]
    done = 0
    for r in rows:
        t = r["pushed_title"] or ""
        if not _RE_EP_DASH.search(t):
            continue
        try:
            ep = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(r['item_key'].rsplit(':', 1)[1])}", timeout=30) or {}
            f = ep.get("episodeFile") or {}
            if int(ep.get("seasonNumber") or 0) != 0 or not ep.get("hasFile") or not _numbered_arc_episode(t, ep):
                continue
            if not f.get("id"):
                f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ep['episodeFileId'])}", timeout=30) or {}
            added = _utc(f.get("dateAdded"))
            mins, want = _minutes((f.get("mediaInfo") or {}).get("runTime")), int(ep.get("runtime") or 0)
            if (not 0 <= added - int(r["pushed_at"]) <= 2 * _DAY or not mins or not want or mins >= 0.6 * want
                    or not audit.downloaded_file("sonarr", f["id"])):
                continue
            audit.delete_arr_bad_file("sonarr", f["id"], trigger_search=True, blocklist=True)
            config.diag_log("HUNT", f"Undid '{t[:90]}': episode of a TV arc ({mins:.0f} min), not the {want}-min special '{ep.get('title')}'; slot searched again")
            done += 1
        except Exception as ex:
            print(f"[WARN] Numbered special check: {str(ex)[:120]}")
    return done


_RE_WHOLE_SEASON = _re.compile(r"\bS\d{1,2}\b(?!\s*E\d)|\bSeason\s*\d", _re.I)


def _season_for_special(t, ep, size):
    """A whole season under a special's title: 'Pandora In The Crimson Shell Ghost Urn S01', 16 GB, for the 25-minute OVA
    'Ghost Urn' (the show itself is called that). An OVA pack calls itself one, or is as small as an OVA. -> bool"""
    t = _re.sub(r"[._]", " ", t or "")
    mins = int(ep.get("runtime") or 0)
    return bool(mins >= 5 and _RE_WHOLE_SEASON.search(t) and not _re.search(r"\b(?:OVAs?|OADs?|ONAs?|specials?|movies?|film|S00\w*|special edition)\b", t, _re.I)
                and (int(size or 0) > mins * 0.35e9 or _show_is_called(ep)))


def _show_is_called(ep):
    """The special has a name that AniDB also gives a whole TV series ('Pandora in the Crimson Shell: Ghost Urn' is both the
    OVA and the 12 episodes): 'Ghost Urn S01' is the series then, however small. -> bool"""
    from . import animedb
    return any(str(h.get("type") or "").upper() == "TV" and int(h.get("episodes") or 0) > 3 for h in animedb.lookup_title(ep.get("title") or ""))


def _special_override(sid, ep, specials, show_title, prowlarr_titles, profile_id=None, failed=()):
    """Sonarr's own search for one special (S00), then a grab onto that episode of the one release named for it:
    its title matches this special and no other special of the show, it is alive, not foreign-only, not a bundle,
    and Sonarr refused it only for numbering, mapping or score. -> release title or None"""
    res = http_pool.arr_req("sonarr", "GET", f"/api/v3/release?episodeId={int(ep['id'])}", timeout=240) or []
    best, done = None, _imported_titles(sid)
    for r in res:
        t = r.get("title") or ""
        if not t or t in failed or not _alive(r) or _foreign_only(t) or _bundle(t) or _RE_SUBS_ONLY.search(t):
            continue
        if _norm_rel(t) in done or any("crc:" + m.upper() in done for m in _RE_CRC.findall(t)):
            continue   # failed or used here before (same post under another name)
        rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in r.get("rejections") or []]
        if any(not _RE_OVERRIDABLE.search(x or "") for x in rej):
            continue   # blocklisted, wrong quality, language...: still out
        if int(r.get("customFormatScore") or 0) < 0:
            pen = {x.lower() for x in _penalised_formats(r, profile_id)} if profile_id else {"?"}
            if not pen or not pen <= _LAST_RESORT_PENALTIES:
                continue   # a format you penalise (foreign subs, raws): only AV1 / low-quality groups as a last resort
        named = parser.norm_title(show_title) and parser.norm_title(show_title) in parser.norm_title(t)
        if not _special_match(t, ep, bool(named), show_title):
            continue
        if _season_for_special(t, ep, r.get("size")):
            continue
        if _numbered_arc_episode(t, ep):
            # 'Kimetsu no Yaiba Hashira Geiko Hen - 02' is episode 2 of the Hashira Training TV arc, not the
            # compilation film called 'Hashira Geiko-hen' (S00E15): a numbered episode of the arc the special is named for
            continue
        if not _the_only_special(t, ep, specials, bool(named), show_title):
            continue   # names several specials: a pack or ambiguous
        mapped = int(r.get("mappedSeriesId") or 0)
        if mapped and mapped != int(sid):
            continue
        key = (t in prowlarr_titles, int(r.get("customFormatScore") or 0) >= 0, int(r.get("qualityWeight") or 0), int(r.get("seeders") or 0))
        if best is None or key > best[0]:
            best = (key, r)
    if not best:
        return None
    r = best[1]
    http_pool.arr_req("sonarr", "POST", "/api/v3/release", payload={
        "guid": r.get("guid"), "indexerId": r.get("indexerId") or 0, "shouldOverride": True, "seriesId": int(sid),
        "episodeIds": [int(ep["id"])], "quality": r.get("quality"), "languages": r.get("languages") or []}, timeout=60)
    return r.get("title")


def _radarr_result_fits(r, m, own_names):
    """A result of Radarr's own search is for this film: Radarr maps it to it ('mappedMovieId'; 'movieId' is always empty
    there, so 'My Hero Academia: Heroes Rising' was taken for the 3-minute 'All Might Rising'), its words do, and no
    release far too big for the length (1 GB + 0.8 GB a minute). -> bool"""
    t = r.get("title") or ""
    if int(r.get("mappedMovieId") or 0) != int(m["id"]) or _movie_title_ok(t, m, own_names) <= 0:
        return False
    if int(m.get("runtime") or 0) and int(r.get("size") or 0) > 1e9 + 0.8e9 * int(m["runtime"]):
        return False
    return _own_search_ok(t, m, own_names)


_SEARCHED = {}


def _interactive(arr, query):
    """Sonarr/Radarr's own search, kept for 10 minutes: a film's next-best and override look at the same results, and one
    search asks every indexer (up to 4 minutes)."""
    k, now = (arr, query), time.time()
    if k not in _SEARCHED or now - _SEARCHED[k][0] > 600:
        _SEARCHED.clear()   # only the last one is worth its memory
        _SEARCHED[k] = (now, http_pool.arr_req(arr, "GET", f"/api/v3/release?{query}", timeout=240) or [])
    return _SEARCHED[k][1]


def _next_best(arr, query, want, failed=()):
    """Sonarr/Radarr's own interactive search, then 'download anyway' for the best release refused ONLY for the
    minimum custom-format score (score >= 0). want(r) says whether a result is for the wanted item.
    -> (title, score) or None"""
    res = _interactive(arr, query)
    best = None
    for r in res:
        rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in r.get("rejections") or []]
        fs = _fallback_score(rej, r)
        if fs is None or (r.get("title") or "") in failed or not want(r):
            continue
        key = (fs, int(r.get("qualityWeight") or 0), -int(r.get("ageHours") or 0))
        if best is None or key > best[0]:
            best = (key, r)
    if not best:
        return None
    r = best[1]
    http_pool.arr_req(arr, "POST", "/api/v3/release", payload={"guid": r.get("guid"), "indexerId": r.get("indexerId") or 0}, timeout=60)
    return r.get("title"), best[0][0]


# ------------------------------------------------------------------------------------------------ Sonarr
_RE_RANGE = _re.compile(r"(?:^|[\s(\[#_.-])(\d{1,4})\s*(?:-|~|to)\s*(\d{1,4})(?:\s*(?:fin|end|complete))?(?=$|[\s)\]_.])", _re.I)
_RE_SEASON_ONLY = _re.compile(r"\b(?:S|Season\s*)(\d{1,2})\b(?!\s*E\d)", _re.I)
_RE_MULTI_SEASON = _re.compile(r"\bS\d{1,2}\s*(?:\+|-|~|&|and)\s*S?\d{1,2}\b|\bseasons?\s*\d+\s*(?:-|~|&|and)\s*\d+", _re.I)


def _episode_range(rel_title):
    """A batch's episode range ('01-03', '(01-14)', '#01-04'), ignoring resolutions and years: (first, last) or None."""
    for m in _RE_RANGE.finditer(rel_title):
        a, b = int(m.group(1)), int(m.group(2))
        if 0 < a < b <= 2000 and b - a < 400 and not (a >= 1900 or b >= 1900):
            return a, b
    return None


def _explicit_single(rel_title, ep):
    """The release itself names exactly this one episode (SxxEyy or its absolute number), not a range or a pack."""
    p = parser.parse_anime_filename(rel_title)
    if p.get("ep_end") and p["ep_end"] != p["episode"]:
        return False
    if _episode_range(rel_title) or _RE_MULTI_SEASON.search(rel_title):
        return False
    s, e, a = ep.get("seasonNumber"), ep.get("episodeNumber"), ep.get("absoluteEpisodeNumber")
    if p["season"] is not None and p["episode"] is not None:
        return p["season"] == s and p["episode"] == e
    return p["episode"] is not None and a is not None and p["episode"] == a


_ORDINALS = {"second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "sixth": 6, "6th": 6}


def _named_season(rel_title):
    """The season a name says in words: '[Cleo]Mobile.Suit.Gundam.00.Second.Season.-.08' -> 2, else None"""
    m = _re.search(r"\b(second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th)[ ._-]+season\b", rel_title or "", _re.I)
    return _ORDINALS[m.group(1).lower()] if m else None


def _season_tag(rel_title):
    """The one season a name is tagged with, without an episode: 'My Little Sister ... S2 (BD Remux) | Oreimo 2' -> 2, else None"""
    tags = {int(x) for x in _re.findall(r"\bS(\d{1,2})\b(?!\s*E?\d)", rel_title or "")}
    return next(iter(tags)) if len(tags) == 1 else None


def _covers(rel_title, ep):
    """Does a release name (by its own numbering) contain this Sonarr episode?"""
    p = parser.parse_anime_filename(rel_title)
    s, e, a = ep.get("seasonNumber"), ep.get("episodeNumber"), ep.get("absoluteEpisodeNumber")
    if _RE_MULTI_SEASON.search(rel_title):
        return False   # multi-season batches: never guessed at
    if len({int(x) for x in _re.findall(r"\b(?:S|Season\s?)(\d{1,2})\b(?!\s*E?\d)", rel_title, _re.I)}) > 1:
        return False   # 'K-On! [S1 [Dual Audio] + S2 [Triple Audio] + OVAs]' too
    word = _named_season(rel_title)
    tag = _season_tag(rel_title)
    if tag and s and tag != s and p["season"] is None and p["episode"] is not None and p["episode"] != ep.get("absoluteEpisodeNumber"):
        return False
    if tag and s == 1 and tag > 1 and p["season"] is None:
        return False   # '... S2 (BD Remux) | Oreimo 2' is not S01E02
    if word and s and word != s and not (p["season"] == s) and word in {int(x.get("seasonNumber") or 0) for x in (ep.get("series") or {}).get("seasons") or []}:
        return False   # 'Gundam 00 Second Season - 08' is not S01E08
    if _re.search(r"(?<!ep)(?<!eps)(?<!vol)(?<!episode)(?<!episodes)[ ._][2-9]-[1-9]\d(?=[\s._\[(]|$)", rel_title, _re.I) and not _re.search(r"\bS\d", rel_title):
        return False   # 'Birdy.Decode.2-12': episode 12 of season 2 or episodes 2 to 12, nobody can tell
    rng = _episode_range(rel_title)
    if p["season"] is not None and p["episode"] is not None:
        end = p.get("ep_end") or p["episode"]
        return p["season"] == s and p["episode"] <= e <= end
    if s == 0 and not _re.search(r"\bS00\b|\bseason\s*0\b", rel_title, _re.I):
        # a bare number never means a special: '[sam] One Punch Man S2 - OVA - 03' is the second season's third OVA,
        # not S00E02, whose TVDB absolute number happens to be 3. Specials are found by S00Exx or by their own title
        return False
    if rng:
        m = _RE_SEASON_ONLY.search(rel_title)
        if m and int(m.group(1)) != s:
            return False
        return rng[0] <= (e if m else (a or e)) <= rng[1]
    if p["episode"] is not None and a:
        end = p.get("ep_end") or p["episode"]
        return p["episode"] <= a <= end
    # a whole-season pack ("S02", "Season 2") without any episode numbers
    m = _RE_SEASON_ONLY.search(rel_title)
    return bool(m and int(m.group(1)) == s)


_RE_REGULAR_EP = _re.compile(r"\bS0*[1-9]\d?E\d{1,4}\b", _re.I)
_RE_EP_DASH = _re.compile(r"[\s._]-[\s._]\d{1,3}(?:v\d)?(?=[\s._\[(]|$)|\bE\d{1,3}\b", _re.I)   # '... - 02', '.-.02.', 'E02'
SPECIAL_QUERIES = 5           # specials searched by their own title, per series per run


def _special_words(ep, show_title=""):
    """A special's own title words, without the show's name ('Cat's Eye - The Movie' has none of its own)."""
    return audit._title_tokens(ep.get("title") or "") - audit._title_tokens(show_title or "")


def _only_the_show(rel_title, ep, show_titles):
    """The special's title is the show's own name and at most a letter or two: 'Mo Dao Zu Shi Q (The Founder of Diabolism
    Q)'. Every release of the show 'names' it (season 2's '[Erai-raws] Mo Dao Zu Shi 2 - 01 ~ 08' was sent for it), so
    the letter has to be there and a numbered run of episodes is never it. -> bool"""
    norm = lambda t: set(parser.norm_title(_re.sub(r"[._]", " ", t or "")).split())
    show = set().union(*[norm(t) for t in show_titles if t])
    extra = norm(ep.get("title")) - show - {"the", "of", "a"}
    if any(len(w) > 2 for w in extra):
        return False
    return not extra or not extra <= norm(rel_title) or bool(_RE_SERIES_MARK.search(rel_title or ""))


def _named_like_an_arc(ep):
    """A film-length special whose title is exactly a TV season's: Demon Slayer S00E15 'Kimetsu no Yaiba: Hashira
    Geiko-hen' is a 103-min compilation film, and also the name of the 8-episode Hashira Training arc. Every release
    of the arc 'named' it (three grabs in a day), so there the release has to say it is the film. -> bool"""
    if int(ep.get("runtime") or 0) < 60:
        return False
    try:
        from . import animedb
        return any(str(h.get("type") or "").upper() in ("TV", "ONA") and int(h.get("episodes") or 0) > 1
                   for h in animedb.lookup_title(ep.get("title") or ""))
    except Exception:
        return False


def _names_other_work(rel_title, ep, show_title, words):
    """A release that carries a special's title but not its show's name: does it belong to something else? 'Kizuna Much
    Ado About Nothing (2001)' was grabbed for Brynhildr's 2014 special 'Much Ado About Nothing': another name stands
    before the title, and the year is another one. -> bool"""
    air = str(ep.get("airDateUtc") or ep.get("airDate") or "")[:4]
    if air.isdigit() and _other_year(rel_title, int(air)):
        return True
    # 'BBC.Much.Ado.About.Nothing.2022.1080p.HDTV': a year without brackets, in the place where scene names have it
    bare = _re.findall(r"(?<=[._ ])((?:19|20)\d\d)(?=[._ ](?:\d{3,4}[pi]|REMUX|WEB|HDTV|BluRay|BDRip|BRRip|DVD|x26[45]|XviD))", rel_title or "", _re.I)
    if air.isdigit() and bare and all(abs(int(y) - int(air)) > 1 for y in bare):
        return True
    if _re.search(r"\b(?:BBC|MVGroup|ITV|PBS|HBO)\b", _re.sub(r"[._]", " ", rel_title or "")):
        return True   # documentaries and television plays
    ser = ep.get("series") or {}
    known = [show_title, ser.get("title") or ""] + [a.get("title") or "" for a in ser.get("alternateTitles") or []]
    if ser.get("tvdbId"):
        try:
            known += list(audit._anidb_titles(ser["tvdbId"]) or [])
        except Exception:
            pass
    own = {w for t in known for w in parser.norm_title(t).split()}
    text = parser.norm_title(_re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel_title)).split()
    at = next((i for i, w in enumerate(text) if w in words), 0)
    before = [w for w in text[:at] if len(w) >= 4 and w.isalpha() and not _RE_SP_KIND.fullmatch(w)]
    return bool(before) and not any(w in own for w in before)


def _titled_despite_number(rel_title, ep, show_title, regular=None):
    """A streaming service numbers a special on: 'That.Time.I.Got.Reincarnated.as.a.Slime.S03E48.Digression.Luminus.Memories' is the
    special 'Digression: Luminus Memories', 'Scissor.Seven.S01E13.King.of.Chicken.Part.II' the special of that name. Only with the
    special's whole title, and when no regular episode of that number answers to it. -> bool"""
    if not audit._carries_title(rel_title, ep.get("title"), show_title):
        return False
    p = parser.parse_anime_filename(rel_title)
    if regular is None:
        try:
            sid = int(ep.get("seriesId") or 0)
            regular = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []) if sid else []
        except Exception:
            return False
    e = next((x for x in regular if int(x.get("seasonNumber") or 0) and (x.get("seasonNumber"), x.get("episodeNumber")) == (p.get("season"), p.get("episode"))), None)
    if e is None:
        return bool(regular)
    mine, its = (set(parser.norm_title(x.get("title") or "").split()) for x in (ep, e))
    return not its <= set(parser.norm_title(_re.sub(r"[._]", " ", rel_title)).split()) and not mine & its - set(parser.norm_title(show_title or "").split()) - {"the", "of", "a", "and", "part", "episode"}


def _the_only_special(t, ep, specials, named, show_title):
    """This special and no other of the show. Titles that differ by a number alone ('Clementine Fugitive Version Episode 1', '2',
    '3') are told apart by it, or by the release's own S00E44. -> bool"""
    hits = [sp for sp in specials if _special_match(t, sp, named, show_title)]
    if len(hits) > 1:
        m = _re.search(r"\bS00E0*(\d{1,3})\b", t or "", _re.I)
        flat = _re.sub(r"\bS\d+E\d+\b|\[[^\]]*\]|\b\d{3,4}p\b", " ", t or "", flags=_re.I)
        nums = lambda sp: {int(x) for x in _re.findall(r"\d+", sp.get("title") or "")}
        said = {int(x) for x in _re.findall(r"(?<![\d.])\d{1,3}(?![\d.])", flat)}
        same = len({frozenset(audit._title_tokens(sp.get("title") or "")) for sp in hits}) == 1
        if same and m:
            hits = [sp for sp in hits if int(sp.get("episodeNumber") or 0) == int(m.group(1)) and nums(sp) <= said]
        elif same:
            hits = [sp for sp in hits if nums(sp) and nums(sp) <= said]
    return len(hits) == 1 and int(hits[0].get("id") or 0) == int(ep.get("id") or 0)


def _special_match(rel_title, ep, named, show_title=""):
    """A special (S00) is released under its own title, not S00Exx: the release must contain that title (2+ words
    beyond the show's name when it also names the show, 3+ and nearly all of them when it doesn't) and not be a
    regular episode."""
    words = _special_words(ep, show_title)
    if len(words) < 2:
        return False
    p = parser.parse_anime_filename(rel_title)
    if (_RE_REGULAR_EP.search(rel_title) or p.get("episode") is not None and p.get("season") not in (None, 0)) and not _titled_despite_number(rel_title, ep, show_title):
        return False   # 'Cat's Eye S1 - 11' is a regular episode
    if _named_like_an_arc(ep) and not _RE_FILM_WORD.search(_re.sub(r"[._]", " ", rel_title)) and not _RE_S00.search(rel_title):
        return False
    rel = audit._title_tokens(_re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel_title))
    hit = len(words & rel) / len(words)
    if not named and not audit._in_one_piece(rel_title, ep.get("title")):
        return False   # 'On That Back' was found in pieces in another show's long name: 'on Time ... Back Attacker ... That Rumor'
    return hit >= 0.75 if named else (len(words) >= 3 and hit >= 0.9 and not _names_other_work(rel_title, ep, show_title, words))


def _radarr_names():
    """Every Radarr movie's titles."""
    def _build():
        out = []
        if not config.ANIME_RADARR_URL:
            return out
        for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []:
            names = [m.get("title") or "", m.get("originalTitle") or ""] + [a.get("title") or "" for a in m.get("alternateTitles") or []]
            out.append((m.get("title"), [n for n in names if n]))
        return out
    return config.ttl_cached("radarr_title_words", 900, _build)


def _numbers(t):
    t = _re.sub(r"\b(19|20)\d\d\b", " ", t or "")
    nums = {int(x) for x in _re.findall(r"\b\d{1,3}\b", t)}
    nums |= {_ROMAN[x.lower()] for x in _re.findall(r"\b(ii|iii|iv|vi|vii|viii|ix)\b", t, _re.I)}
    return nums


def _same_title(a, b, df):
    """Two titles name the same work: their distinctive words agree (no rare word on only one side) and so do their
    numbers ('Part 1' is not 'Part 3', 'Konoha Who Leapt' is not 'The Girl Who Leapt')."""
    # 'motion' and 'picture' are in no series title, so they counted as rare words: 'Air: The Motion Picture' was taken
    # for 'Samurai X: The Motion Picture' and deleted as its duplicate
    wa, wb = audit._title_tokens(a) - _GENERIC_TITLE, audit._title_tokens(b) - _GENERIC_TITLE
    if len(wa) < 2 or len(wb) < 2 or _numbers(a) != _numbers(b):
        return False
    if any(audit._word_weight(t, df) >= 1.0 for t in wa ^ wb):
        return False
    shared = sum(audit._word_weight(t, df) for t in wa & wb)
    return shared / max(sum(audit._word_weight(t, df) for t in wa), sum(audit._word_weight(t, df) for t in wb)) >= 0.8


_GENERIC_FILM = {"the", "movie", "film", "gekijouban", "gekijoban", "theatrical", "version", "and", "motion", "picture", "feature"}
_GENERIC_TITLE = {"motion", "picture", "film", "films", "theatrical", "version", "gekijouban", "gekijoban", "feature"}


def _franchise_same(ep_title, show_title, radarr_title):
    """Sonarr names a film by its own title ('Fade to Black'), Radarr with the franchise ('Bleach the Movie: Fade to
    Black'). Same work when the Radarr title names the franchise and, without the show's words and generic film words,
    both carry the same distinctive words (2+); numbers must agree when the special has any ('Part 1' is not 'Part 3')."""
    show = _stem_tokens(show_title or "")
    if not show:
        return False
    rw = _stem_tokens(radarr_title)
    if not (rw & show):
        return False
    if (all(_re.search(r"motion picture", t or "", _re.I) for t in (ep_title, radarr_title)) and _stem_tokens(ep_title) & show - _GENERIC_FILM
            and not (_stem_tokens(ep_title) | rw) - show - _GENERIC_FILM and rw & show - _GENERIC_FILM and _numbers(ep_title) == _numbers(radarr_title)):
        return True   # 'Nadia: The Motion Picture' of the show 'Nadia: The Secret of Blue Water', nothing else named on either side
    ew = _stem_tokens(ep_title) - show - _GENERIC_FILM
    rw = rw - show - _GENERIC_FILM
    if len(ew) < 2 or ew != rw:
        return False
    en = _numbers(ep_title)
    return not en or en == _numbers(radarr_title)


def _special_in_radarr(ep, show_title=""):
    """A Sonarr special that Radarr already has as a movie (a film listed as S00Exx). -> the Radarr title or None"""
    t = ep.get("title") or ""
    compact = lambda x: _re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    if len(compact(t)) >= 5:
        # 'Gantz:O' is Radarr's 'GANTZ:O'; 'Resurrection 'F'' of Dragon Ball Z is 'Dragon Ball Z: Resurrection 'F''
        same = {compact(t), compact(f"{show_title} {t}")}
        for title, names in _radarr_names():
            if any(compact(n) in same for n in names):
                return title
    if len(audit._title_tokens(t)) < 2:
        return None
    df = audit._title_df()
    for title, names in _radarr_names():
        if any(_same_title(t, n, df) or _franchise_same(t, show_title, n) for n in names):
            return title
    return None


def _special_in_other_series(ep, sid, show_title):
    """A special that is an episode of another series you have in Sonarr, with a file there: TVDB lists all of
    'Magi: Adventure of Sinbad' as Magi: The Labyrinth of Magic S00E01-18, and the Hunter downloaded episodes 9-12
    again into Magi's specials. Only series that share the show's first word are compared, and only titles of 10+
    letters. -> that series' title or None"""
    norm = lambda x: _re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    bare = lambda x: _re.sub(r"(?i)^\s*(?:episode|ep\.?|part)\s*#?\d+\s*[:.\-]\s*", "", str(x or ""))   # 'Episode 9: The Run'
    t = norm(ep.get("title"))
    first = (parser.norm_title(show_title).split() or [""])[0]
    if len(t) < 5 or len(first) < 3:
        return None
    stop = {"the", "and", "of", "a", "an", "pt", "part", "to", "in"}
    def words(x):
        return {w for w in parser.norm_title(str(x or "")).split() if w not in stop and len(w) >= 3}
    tw = words(ep.get("title"))
    def same(et):
        # the same title, or the same words in another order ('D'Arby the Gambler' / 'Gambler D'Arby'); a short title
        # ('Justice') only when it is the whole title on both sides
        if norm(et) == t:
            return len(t) >= 10 or len(tw) >= 1
        ew = words(et)
        return len(tw) >= 2 and len(ew) >= 2 and len(tw & ew) / len(tw | ew) >= 0.6
    day = parser.parse_date(ep.get("airDate"))
    def near(e):
        # 'Farewell to Space Battleship Yamato' is the film of 1978, 'Farewell, Space Battleship Yamato' an episode of 2019
        d = parser.parse_date(e.get("airDate"))
        return not day or not d or abs((day - d).days) <= 800
    try:
        others = [x for x in config.ttl_cached("sonarr_series_list", 600, lambda: http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or [])
                  if int(x.get("id") or 0) != int(sid) and ((parser.norm_title(x.get("title") or "").split() or [""])[0] == first
                      # or the special's title starts with that series' name: The Fruit of Grisaia S00E16 'Grisaia:
                      # Phantom Trigger - 03. Stargazer' is episode 3 of 'Grisaia: Phantom Trigger'
                      or (len(norm(x.get("title"))) >= 10 and len((x.get("title") or "").split()) >= 2 and t.startswith(norm(x.get("title")))))]
        # nearest names first: of fifteen 'Mobile Suit Gundam ...' only six were looked at, and SEED Destiny's 'Special Edition
        # III' was downloaded again while SEED's own specials held it
        mine = words(show_title)
        others.sort(key=lambda x: (not t.startswith(norm(x.get("title"))), -len(mine & words(x.get("title")))))
        for x in others[:15]:
            eps = config.ttl_cached(f"sonarr_eps:{x['id']}", 3600,
                                    lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(x['id'])}", timeout=60) or [])
            if any(e.get("hasFile") and same(e.get("title")) and near(e) for e in eps):
                return x.get("title")
            # the special's title carries the other series' name before the episode's own: Lupin III S00E62 'The
            # Woman Called Fujiko Mine: Ghost Town' is episode 'Ghost Town' of 'Lupin the Third: The Woman Called
            # Fujiko Mine', which you have
            xt = norm(x.get("title"))
            for e in eps:
                et = norm(bare(e.get("title")))
                if e.get("hasFile") and len(et) >= 6 and t.endswith(et) and len(t) > len(et):
                    head = _re.sub(r"\d+$", "", t[:-len(et)])
                    if (len(head) >= 6 and head in xt) or (len(xt) >= 10 and head == xt):
                        return x.get("title")
    except Exception:
        return None
    return None


# ------------------------------------------------------------------------------------------------ specials
# extras you don't collect. Recaps, digests and compilations are NOT here: many count as part of the main series
# (compilation films, recap episodes between cours, re-edits), so they are collected like any special
_RE_SPECIAL_JUNK = _re.compile(
    r"\b(preview|trailer|commercial|cm|pv|promo|promotional|creditless|clean (?:opening|ending|closing)|nc ?op|nc ?ed|picture drama|making of|"
    r"behind the scenes|interview|live[- ]action|music video|amv|mv|character song|radio|drama cd|audio drama|voice drama|"
    r"commentary|commentaries|production diary|outtakes?|discussion|q ?& ?a|voice actors?|seiyuu?|cast plays|setting image|image collection|"
    r"broadcast commemoration|picture show|staff talk|documentary|late show|sound novel|inside look)\b", _re.I)
# words that are an extra's as often as a story's: 'Live For You!', 'Road to the Top Part 2 - A Glorious Stage', 'NEKOPARA OVA Extra',
# 'Holy Grail War Opening Act Compilation'. They make a special a question for the judge, not a no
_RE_SPECIAL_MAYBE = _re.compile(r"\b(opening|ending|talk|event|live|stage|bonus|extras?|omake|mini|shorts?|chibi|corner|special program)\b", _re.I)
# comes with a volume of the manga: an OAD
_RE_BUNDLED = _re.compile(r"\b(?:manga|novel|volume|vol\.?)\b[^.]{0,80}\b(?:bundles?d?|limited edition|original anime|OVA|OAD)\b|\b(?:OVA|OAD)\b[^.]{0,60}\b(?:vol\.?|volume|limited edition)\b", _re.I)
# a description that hints at one: only a hint (stories mention interviews and voice actors too), so the judge reads it
_RE_OVERVIEW_HINT = _re.compile(
    r"live[- ]action|interview|commentar|behind[- ]the[- ]scenes|making[- ]of|voice (?:cast|act)|main cast|seiyuu?|"
    r"documentary|promotional|variety show|(?:highlight|bonus) video|staff and cast|cast and staff|talk show", _re.I)
_RE_SPECIAL_KEEP = _re.compile(r"\b(ova|oad|ona|movie|film|finale|gaiden|special episode|episode \d+)\b", _re.I)
SPECIAL_SEARCHES = 20         # newly monitored specials Sonarr searches per run (each search hits every indexer)


# ------------------------------------------------------------------------------------- films -> Radarr
FILMS_TO_RADARR_PER_RUN = 10   # Radarr searches each film it adds: kept low for indexer limits
FILM_MIN_MINUTES = 45


def _tmdb_movies_by_aid():
    def _build():
        out = {}
        for k, v in mappings.MAPPINGS.by_tmdb_movie.items():
            for a in (v if isinstance(v, (set, list, tuple)) else [v]):
                out.setdefault(int(a), set()).add(int(k))
        return out
    return config.ttl_cached("hunter_tmdb_movies_by_aid", 3600, _build)


def _anidb_type(aid):
    def _get():
        try:
            return (http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}", timeout=20) or {}).get("Type") or ""
        except Exception:
            return ""
    return config.ttl_cached(f"hunter_anidb_type_{int(aid)}", 86400, _get)


def _film_for_special(show, e):
    """A Sonarr special that is a theatrical film: the mapping lists tie its slot to an AniDB entry of type Movie with
    exactly one TMDB movie id, it runs 45+ minutes (or has no runtime yet), and TMDB's title agrees with Sonarr's.
    -> {"tmdb": id, "title": radarr lookup title, "aid": aid} or None. Short films and OVAs stay in Sonarr."""
    rt = int(e.get("runtime") or 0)
    if rt and rt < FILM_MIN_MINUTES:
        return None
    try:
        mappings.MAPPINGS.refresh_if_needed()
        hits = mappings.MAPPINGS.resolve_episode(tvdb_id=show.get("tvdbId"), season=0, episode=int(e["episodeNumber"]), media_type="show")
    except Exception:
        return None
    from . import speclinks
    known = None if hits else speclinks.entry_of(show.get("tvdbId"), e["episodeNumber"])
    aids = {int(h[0]) for h in hits or []} | ({known[0]} if known else set())
    if len(aids) != 1:
        return None
    aid = next(iter(aids))
    tm = _tmdb_movies_by_aid().get(aid) or set()
    if len(tm) != 1 or _anidb_type(aid) != "Movie":
        return None
    tmdb = next(iter(tm))
    try:
        lk = http_pool.arr_req("radarr", "GET", f"/api/v3/movie/lookup/tmdb?tmdbId={tmdb}", timeout=30) or {}
    except Exception:
        return None
    names = [lk.get("title") or "", lk.get("originalTitle") or ""] + [a.get("title") or "" for a in lk.get("alternateTitles") or []]
    t, df = e.get("title") or "", audit._title_df()
    agree = any(_same_title(t, n, df) or _franchise_same(t, show.get("title") or "", n) for n in names if n)
    if not agree:
        ew = _stem_tokens(t) - _stem_tokens(show.get("title") or "") - _GENERIC_FILM
        agree = len(ew) >= 2 and any(ew <= _stem_tokens(n) for n in names if n)
    yr, ay = int(lk.get("year") or 0), str(e.get("airDate") or "")[:4]
    if not agree or (yr and ay.isdigit() and abs(int(ay) - yr) > 1):
        return None
    return {"tmdb": tmdb, "title": lk.get("title"), "aid": aid, "lookup": lk}


def _shoko_files_for_aid(aid):
    """How many usable files Shoko holds for an AniDB entry, wherever they are (hand-added packs outside Sonarr/Radarr
    too). A dub-only copy (English audio, no Japanese) doesn't count: your profile scores those -10000, so a proper
    release should still be fetched."""
    def _get():
        try:
            sid = int(http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}/Series", timeout=20)["IDs"]["ID"])
            d = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/File?pageSize=200&include=MediaInfo", timeout=30) or {}
            files = d.get("List", d) if isinstance(d, dict) else d
            def usable(f):
                langs = [l for l in f.get("AudioLanguages") or [] if l and l != "None"]
                return not langs or "Japanese" in langs or not (set(langs) <= {"English"})
            return sum(1 for f in files or [] if usable(f))
        except Exception:
            return 0
    return config.ttl_cached(f"hunter_shoko_files_{int(aid)}", 3600, _get)


def owned_outside_arr(series):
    """A Sonarr series with no files of its own whose episodes Shoko already holds elsewhere (a hand-added pack in
    the library): Sonarr thinks it's all missing, but downloading would only duplicate it. -> True/False"""
    if "statistics" not in series and series.get("id"):
        series = dict(series, **(http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(series['id'])}", timeout=30) or {}))
    if int((series.get("statistics") or {}).get("episodeFileCount") or 0) > 0 or not series.get("tvdbId"):
        return False
    try:
        mappings.MAPPINGS.refresh_if_needed()
        aids = mappings.MAPPINGS.lookup(tvdb_id=series["tvdbId"], media_type="show")[:6]
    except Exception:
        return False
    return sum(1 for a in aids if _shoko_files_for_aid(a)) >= max(1, len(aids) // 2)


def _radarr_has_tmdb(tmdb):
    return any(int(m.get("tmdbId") or 0) == int(tmdb) for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or [])


def _add_to_radarr(film, search=True):
    """Add a film to Radarr like the rest of the anime films (the root folder and quality profile most of them use)
    and (unless search=False) let Radarr search for it."""
    movies = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []
    def most(key):
        c = {}
        for m in movies:
            c[m.get(key)] = c.get(m.get(key), 0) + 1
        return max(c, key=c.get) if c else None
    root = most("rootFolderPath") or (http_pool.arr_req("radarr", "GET", "/api/v3/rootfolder", timeout=30) or [{}])[0].get("path")
    body = dict(film["lookup"], qualityProfileId=most("qualityProfileId"), rootFolderPath=root, monitored=True,
                minimumAvailability="released", addOptions={"searchForMovie": bool(search)})
    body.pop("id", None)
    http_pool.arr_req("radarr", "POST", "/api/v3/movie", payload=body, timeout=60)


def _owned_by_date(show, e):
    """A film-length special the mapping lists can't place, but that Shoko already holds: an episode of one of this
    show's AniDB entries with a file, that aired within 3 days of the special and runs within 10 minutes of it
    (Gundam Reconguista in G S00E13-15 'Movie III-V' are episodes 3-5 of AniDB 13108 'Collection', hand-added
    hchcsen remuxes; the lists only map S00E11). Exactly one such episode, or None. -> Shoko episode dict"""
    rt, ad = int(e.get("runtime") or 0), str(e.get("airDate") or "")[:10]
    if (rt and rt < FILM_MIN_MINUTES) or len(ad) != 10 or not show.get("tvdbId"):
        return None
    try:
        import datetime as _dt
        day = _dt.date.fromisoformat(ad)
        mappings.MAPPINGS.refresh_if_needed()
        aids = mappings.MAPPINGS.lookup(tvdb_id=show["tvdbId"], media_type="show")[:8]
    except Exception:
        return None
    try:
        # a crossover film is its own AniDB entry, mapped to neither show ('Lupin The 3rd vs. Cat's Eye' was grabbed
        # for Cat's Eye S00E03 while Lupin III S00E52 already held the remux): the special's own title finds it
        from . import animedb
        for h in animedb.lookup_title(e.get("title") or "", limit=6):
            if h.get("anidb_id") and h.get("year") and abs(int(h["year"]) - day.year) <= 1 and int(h["anidb_id"]) not in aids:
                aids = list(aids) + [int(h["anidb_id"])]
    except Exception:
        pass
    found = []
    for aid in aids:
        def _eps(aid=aid):
            try:
                sid = int(http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}/Series", timeout=20)["IDs"]["ID"])
                return clients.shoko_list_episodes(sid) or []
            except Exception:
                return []
        for se in config.ttl_cached(f"hunter_shoko_eps_{int(aid)}", 3600, _eps):
            try:
                close = abs((_dt.date.fromisoformat(str(se.get("air_date") or "")[:10]) - day).days) <= 3
            except Exception:
                continue
            dur = float(se.get("duration_min") or 0)
            if close and se.get("has_file") and dur >= FILM_MIN_MINUTES and (not rt or abs(dur - rt) <= 10):
                found.append(se)
    return found[0] if len(found) == 1 else None


def route_film(show, e, dry=False):
    """-> 'added' | 'in_radarr' | None. Adds the film to Radarr (or finds it there) and unmonitors the Sonarr special."""
    if partly_monitored(show if show.get("seasons") else (http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(show['id'])}", timeout=30) or show)):
        return None
    queued = config.ttl_cached("hunter_sonarr_queued_eps", 300, lambda: {
        int(x["episodeId"]) for x in (http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=1000", timeout=60) or {}).get("records") or []
        if x.get("episodeId")})
    if int(e["id"]) in queued:
        return None   # Sonarr is already downloading it: let that finish
    film = _film_for_special(show, e)
    if not film:
        own = _owned_by_date(show, e)
        if not own:
            return None
        if not dry and e.get("monitored") and not e.get("hasFile"):
            arrs.monitor([int(e["id"])], False)
            config.diag_log("FILMS", f"'{show.get('title')}' S00E{int(e['episodeNumber']):02d} '{e.get('title')}' is already in your library "
                                     f"(Shoko: '{own.get('title')}', same air date and length): special unmonitored, nothing downloaded")
        return "owned"
    if _shoko_files_for_aid(film["aid"]):
        # already in the library outside Sonarr/Radarr (a hand-added pack): nothing to download
        if not dry and e.get("monitored") and not e.get("hasFile"):
            arrs.monitor([int(e["id"])], False)
            config.diag_log("FILMS", f"'{show.get('title')}' S00E{int(e['episodeNumber']):02d} '{e.get('title')}' is already in your library "
                                     f"outside Sonarr/Radarr: special unmonitored, nothing downloaded")
        return "owned"
    have = _radarr_has_tmdb(film["tmdb"])
    if not dry:
        if not have:
            _add_to_radarr(film)
        if e.get("monitored") and not e.get("hasFile"):
            arrs.monitor([int(e["id"])], False)
        config.diag_log("FILMS", f"'{show.get('title')}' S00E{int(e['episodeNumber']):02d} '{e.get('title')}' is the film '{film['title']}': "
                                 + ("already in Radarr" if have else "added to Radarr (searching)") + "; Sonarr's special unmonitored")
    return "in_radarr" if have else "added"


def partly_monitored(series):
    """You monitor only some regular seasons of this series (Pokémon: just Horizons), usually because your copies of
    the others are good enough: its specials and films are left to you, never monitored, unmonitored or sent to Radarr
    by the app."""
    regular = [x for x in series.get("seasons") or [] if int(x.get("seasonNumber") or 0) > 0
               and int((x.get("statistics") or {}).get("totalEpisodeCount") or 1) > 0]
    return any(x.get("monitored") for x in regular) and any(not x.get("monitored") for x in regular)


def _numbered_clip(e, show):
    """One of a numbered run of clips of a minute or two ('Hensuki ▽ 01' to '12'), by the length AniDB gives: TVDB gives them the
    show's own 25 minutes, and twelve came in. -> bool"""
    n = parser.norm_title(e.get("title") or "")
    if not _re.search(r"[a-z].*\b\d{1,2}$", n) or not show.get("tvdbId"):
        return False
    def clips():
        mappings.MAPPINGS.refresh_if_needed()
        out = []
        for aid in {int(h[0]) for x in show.get("seasons") or [] if int(x.get("seasonNumber") or 0) > 0
                    for h in mappings.MAPPINGS.resolve_episode(tvdb_id=show["tvdbId"], season=int(x["seasonNumber"]), episode=1, media_type="show") or []}:
            try:
                sid = ((http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{aid}/Series", timeout=15) or {}).get("IDs") or {}).get("ID")
                out += [parser.norm_title(x.get("title") or "") for x in clients.shoko_list_episodes(sid) or []
                        if x.get("type") == "Special" and 0 < float(x.get("duration_min") or 0) <= 3] if sid else []
            except Exception:
                continue   # not in Shoko yet
        return out
    return any(c == n or c.startswith(n + " ") for c in config.ttl_cached(f"clips:{show['tvdbId']}", 21600, clips))


def _extra_kind(e, show):
    """What a special's title says about it: 'sure' an extra (or a few minutes with a word of one), 'maybe', or ''."""
    t = _past_the_name(e.get("title"), show)
    if _RE_SPECIAL_JUNK.search(t):
        return "sure"
    if _RE_SPECIAL_MAYBE.search(t):
        return "sure" if 0 < int(e.get("runtime") or 0) < 10 else "maybe"
    return ""


def _past_the_name(title, show):
    """A special's title without the show's name in front: 'Love Live! Nijigasaki High School Idol Club OVA - NEXT SKY' was taken for
    a concert, for the 'Live' in the name. A 'Live' after the name still is one. -> text"""
    flat = lambda t: [w.lower() for w in _re.findall(r"\w+", str(t or ""))]
    words, i = list(_re.finditer(r"\w+", str(title or ""))), 0
    for name in [(show or {}).get("title")] + [x.get("title") for x in (show or {}).get("alternateTitles") or []]:
        n, k = flat(name), 0
        while k < min(len(n), len(words)) and words[k].group().lower() == n[k]:
            k += 1
        i = max(i, k)   # 'Love Live! Sunshine!! Live Action Movie' keeps its own 'Live'
    return str(title or "")[words[i].start():] if 0 < i < len(words) else str(title or "")


def _special_wanted(e, today, show=None):
    """Real content worth keeping: aired, full length (20+ min) or untimed but called an OVA/movie, not a recap,
    preview, picture drama or other extra, and not 'TBA'. A 10-19 minute special counts when it is a real OVA:
    see _real_short_ova."""
    t = (e.get("title") or "").strip()
    if not t or t.upper() in ("TBA", "TBD") or not e.get("airDate") or e["airDate"] > today:
        return False
    kind = _extra_kind(e, show)
    if kind == "sure":
        return False
    rt = int(e.get("runtime") or 0)
    if show is not None:
        if _overview_hint(e) and _judged(e) == "skip":
            return False   # judged by its description: a cast show is one even when AniDB gives it its own entry
        if _numbered_clip(e, show):
            return False
        # an OVA of its own counts at any length (Railgun's 6-minute 'All the Important Things I Learned in a
        # Bathhouse' is AniDB's OVA 'Daiji na Koto wa Zenbu Sentou ni Osowatta'); otherwise the specials judge's
        # verdict decides, at any length: Soul Eater's 51 'Late Show' rebroadcasts run 25 minutes
        if kind == "maybe" and _judged(e) == "skip":
            return False   # 'Sword Art Offline: Extra Edition', whatever AniDB files it under
        if _real_short_ova(e, show):
            return True
        if _RE_BUNDLED.search(str(e.get("overview") or "")) and rt >= 5 and not _overview_hint(e):
            return True   # Seitokai Yakuindomo's 'The 17th volume of the manga will bundle an original anime DVD'
        if kind == "maybe" and _judged(e) != "keep":
            return False   # waits for the judge
        if rt >= 40 and _live_action(e, show):
            return False   # you collect anime only
        v = _judged(e)
        if v:
            # under 10 minutes and no OVA of its own: a gag short ('Shakugan no Shana-tan', 7 min; 'Go! Saitama', 2 min)
            return v == "keep" and (rt == 0 or rt >= 10)
    return rt >= 20 or (rt == 0 and bool(_RE_SPECIAL_KEEP.search(t)))


def _never_wanted(e, show):
    """Live action, or an extra by its description (cast interviews, staff talks, promotion). -> bool"""
    if _judged(e) == "skip" and (_overview_hint(e) or (_judged_by_now(e) and int(e.get("runtime") or 0) < 20)):
        return True
    if _extra_kind(e, show) == "sure" or (0 < int(e.get("runtime") or 0) < min(5, 0.45 * float(show.get("runtime") or 0)) and not _real_short_ova(e, show)):
        return True   # 'Clean Opening', 'Promo 1', 'Mini Anime #9': on since the show was added with everything monitored
    return (int(e.get("runtime") or 0) >= 40 or bool(_re.match(r"\W*live[- ]action", str(e.get("overview") or ""), _re.I))) and _live_action(e, show)


_RE_STAGE = _re.compile(r"^\W*(?:a |the )?(?:stage )?(?:musical|play) (?:by|of|based|adaptation|version|starring)\b|\bTakarazuka Revue\b|\bstage (?:musical|play|adaptation|production)\b", _re.I)


def _live_action(e, show):
    """A film-length special TMDB knows as a live-action film (Lupin III S00E02 'Strange Psychokinetic Strategy',
    1974), tried both as '<show>: <title>' and as the title alone. -> bool"""
    t = (e.get("title") or "").strip()
    y = str(e.get("airDate") or "")[:4]
    if _re.match(r"\W*live[- ]action\b\W*", str(e.get("overview") or ""), _re.I):
        return True   # TVDB says so: '(Live Action) Two alchemist brothers go on a quest ...'
    if _RE_STAGE.search(str(e.get("overview") or "")):
        return True   # Lupin III S00E70: 'Musical by the Takarazuka Revue ...'
    if not t or not y.isdigit():
        return False
    try:
        from . import animedb
        qs = (f"{show.get('title') or ''}: {t}", t)
        if any(animedb.lookup_title(q, limit=1) for q in qs):
            return False   # AniDB lists it: anime ('Lupin III: Pilot Film' has no Animation genre on TMDB)
        return any(animedb.tmdb_live_action(q, int(y)) for q in qs) and (
            int(y) >= 2000 or _model_says_live(e, show))   # TMDB's genres are complete for newer films
    except Exception:
        return False


def _model_says_live(e, show):
    """TMDB forgets the Animation genre on some old films (the 1983 compilation of 'Space Battleship Yamato III'), so the
    model has to agree that it is live action. Asked once per special; no answer -> False, nothing changes."""
    k = -int(e.get("id") or 0)   # kept beside the specials judge's verdicts, under the negative id
    with db.db_conn() as c:
        _judged_table(c)
        r = c.execute("SELECT verdict FROM specials_judged WHERE episode_id=?", (k,)).fetchone()
    if r:
        return r[0] == "live"
    prompt = ("Is this film LIVE ACTION (real actors on camera) or ANIMATED (anime, also a compilation or recap of an anime)?\n"
              "The film database lists it without the genre Animation: true for live-action adaptations, but it is also often "
              "just forgotten for old anime films.\n"
              f"SERIES: {show.get('title')} ({show.get('year') or '?'})\nFILM: {e.get('title')} ({str(e.get('airDate') or '?')[:4]}, "
              f"{int(e.get('runtime') or 0)} min)\nDESCRIPTION: {' '.join(str(e.get('overview') or '').split())[:300]}\n"
              'Respond ONLY with JSON: {"kind": "live"|"animated"}')
    try:
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0, "num_ctx": config.LLM_NUM_CTX, "num_predict": 60},
            "messages": [{"role": "user", "content": prompt}]}, timeout=120)
        txt = ((resp.get("message") or {}).get("content") or "").strip()
        kind = str(json.JSONDecoder().raw_decode(txt, txt.find("{"))[0].get("kind") or "").lower()
    except Exception as ex:
        print(f"[WARN] Live action check: {show.get('title')}: {str(ex)[:120]}")
        return False
    if kind not in ("live", "animated"):
        return False
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO specials_judged (episode_id, series_id, label, verdict, ts, described) VALUES (?,?,?,?,?,1)",
                  (k, int(show.get("id") or 0), str(e.get("title") or "")[:80], kind, int(time.time())))
    return kind == "live"


def _judge_candidates(eps, today, show):
    """A show's missing, aired specials still waiting for the judge's verdict."""
    return [e for e in eps if e.get("seasonNumber") == 0 and not e.get("hasFile")
            and (e.get("title") or "").strip().upper() not in ("", "TBA", "TBD") and e.get("airDate") and e["airDate"] <= today
            and (int(e.get("runtime") or 0) == 0 or int(e.get("runtime") or 0) >= 10)
            and _extra_kind(e, show) != "sure" and (_judged(e) is None or not _judged_by_now(e))
            and (_overview_hint(e) or not _real_short_ova(e, show))]


SPECIALS_JUDGE_PER_RUN = 40   # shows whose short specials the model sorts per run (each one call)


def _overview_hint(e):
    return bool(_RE_OVERVIEW_HINT.search(str(e.get("overview") or "")))


def _judged_table(c):
    c.execute("CREATE TABLE IF NOT EXISTS specials_judged (episode_id INTEGER PRIMARY KEY, series_id INTEGER, label TEXT, verdict TEXT, ts INTEGER)")
    if "described" not in {r[1] for r in c.execute("PRAGMA table_info(specials_judged)")}:
        c.execute("ALTER TABLE specials_judged ADD COLUMN described INTEGER DEFAULT 0")   # 1: the judge read the description
    if "rules" not in {r[1] for r in c.execute("PRAGMA table_info(specials_judged)")}:
        c.execute("ALTER TABLE specials_judged ADD COLUMN rules INTEGER DEFAULT 0")


JUDGE_RULES = 3   # raised when the judge's instructions change: the undecided ones of every show are judged again, the old verdict counts until then


def _judged_by_now(e):
    """The verdict was given under today's instructions. -> bool"""
    try:
        with db.db_conn() as c:
            _judged_table(c)
            r = c.execute("SELECT rules FROM specials_judged WHERE episode_id=?", (int(e["id"]),)).fetchone()
        return bool(r and int(r[0] or 0) >= JUDGE_RULES)
    except Exception:
        return False


def _judged(e):
    """The judge's verdict. A 'keep' given from the title alone doesn't count when the description hints at an extra
    ('The Transmutation of a Phenomenon' is 'Interviews with the english cast'): it is judged again with it."""
    try:
        with db.db_conn() as c:
            _judged_table(c)
            r = c.execute("SELECT verdict, described FROM specials_judged WHERE episode_id=?", (int(e["id"]),)).fetchone()
        if not r or (r[0] == "keep" and not r[1] and _overview_hint(e)):
            return None
        return r[0]
    except Exception:
        return None


def judge_short_specials(show, cands):  # any length
    """The specials you don't want are picture shows (stills with narration), commentaries, cast shows, production
    diaries and gag shorts; every other special counts, however short. Titles alone don't always tell (Railgun's six
    'MMR: Much More Railgun' are gag shorts; One-Punch Man's 12-minute specials are real OVAs): the model sorts a show's
    undecided ones in one call and its verdicts are kept. -> {episode_id: 'keep'|'skip'}"""
    if not cands:
        return {}
    lines = "\n".join(f"{int(e['id'])}: S00E{int(e.get('episodeNumber') or 0):02d} '{e.get('title') or ''}' ({int(e.get('runtime') or 0)} min, {str(e.get('airDate') or '?')[:4]})"
                       + (f" DESCRIPTION: {' '.join(str(e.get('overview')).split())[:260]}" if str(e.get("overview") or "").strip() else "")
                       for e in cands[:40])
    prompt = ("You sort the SPECIALS of an anime series for a collector.\n"
              "SKIP only these kinds: picture shows / picture dramas (still images with voice), commentaries (audio or "
              "animated), cast or voice-actor shows, staff talks, production diaries, making-of or storyboard comparisons, "
              "rebroadcast or 'late show' versions of TV episodes, live-action films or dramas, promotional introductions "
              "('What's <series>', pre-broadcast specials with the cast), concerts and stage events (filmed people), voice dramas, character "
              "introductions, mock talk shows by the characters ('Sword Art Offline'), demonstration films (an 'Air Show' of the series' machines), and gag shorts (a numbered run of short comedy/chibi bonus clips named alike, or a chibi spin-off in short parts).\n"
              "KEEP everything else: OVAs, OADs, ONAs, story specials, extra episodes, bonus episodes with a story, "
              "crossovers, prologues, epilogues, and also recaps, digests, compilation films and re-edits (they count as "
              "part of the series) - even when short.\n"
              "These are KEEP too, although they look like extras: an episode that came with a volume of the manga (OAD; its title is often "
              "two or three chapter titles joined by ' / '); 'Playback', 'Catch-Up', 'Retrospective', 'Compilation', 'Soushuuhen', 'Special "
              "Edition: Episode 1' (recaps and re-edits of the anime); a story in numbered parts '(1)', '(2)'; an animated omnibus of several short stories in one special ('Compilation Extra', 'EXTRA PART'); an animated special made for a "
              "festival or a tour; titles with 'Live', 'Stage', 'Extra' or 'Opening' that belong to a story.\n"
              "The minutes may be the show's usual length, filled in by the database: a short clip can be listed with 25.\n"
              "Where a DESCRIPTION is given it decides, not the title: skip when the special itself IS an interview, cast or "
              "staff appearance, live-action program or promotion; keep when it tells an animated story or is a recap, "
              "even if the text mentions actors, a stage play or an interview.\n"
              + llm_agent.lessons_for("specials", f"{show.get('title')} " + " ".join(str(e.get('title') or '') for e in cands[:40])) +
              f"SERIES: {show.get('title')} ({show.get('year') or '?'})\nSPECIALS:\n{lines}\n"
              'Respond ONLY with JSON: {"<id>": "keep"|"skip", ...} for every id.')
    try:
        resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.05, "num_ctx": config.LLM_NUM_CTX, "num_predict": 900},
            "messages": [{"role": "user", "content": prompt}]}, timeout=180)
        txt = ((resp.get("message") or {}).get("content") or "").strip()
        j, _ = json.JSONDecoder().raw_decode(txt, txt.find("{"))
    except Exception as ex:
        print(f"[WARN] Specials judge: {show.get('title')}: {str(ex)[:120]}")
        return {}
    ids = {int(e["id"]) for e in cands[:40]}
    out = {int(k): str(v).lower() for k, v in (j or {}).items() if str(k).isdigit() and int(k) in ids and str(v).lower() in ("keep", "skip")}
    with db.db_conn() as c:
        _judged_table(c)
        c.executemany(f"INSERT OR REPLACE INTO specials_judged (episode_id, series_id, label, verdict, ts, described, rules) VALUES (?,?,?,?,?,1,{JUDGE_RULES})",
                      [(i, int(show["id"]), next((str(e.get("title") or "")[:80] for e in cands if int(e["id"]) == i), ""), v, int(time.time()))
                       for i, v in out.items()])
    return out


_RE_SHORT_OVA = _re.compile(r"\b(?:OVA|OAD)\b", _re.I)


def _real_short_ova(e, show):
    """A 10-19 minute special is mostly a bonus short (commentaries, chibi gags, cast games), but some are real OVAs:
    Fullmetal Alchemist: Brotherhood's 'Yet Another Man's Battlefield' (18 min), Guilty Crown 'Lost Christmas',
    Naruto's OVAs. Real when the title says OVA/OAD, when AniDB (by the TVDB mapping) files it as an episode of its own
    OVA/ONA/special/film entry of 10+ minutes, or when AniDB has an entry of that name of 10+ minute episodes, at most
    4 of them, whose title shares a word with the show ('Sword Art Offline' has 9: bonus shorts). -> bool"""
    t = (e.get("title") or "").strip()
    rt = int(e.get("runtime") or 0)
    if _RE_SHORT_OVA.search(t) and (rt == 0 or rt >= 5):
        return True   # ('Kenichi: OVA Special 4' runs 2 minutes)
    try:
        from . import animedb, speclinks
        if show.get("tvdbId"):
            mappings.MAPPINGS.refresh_if_needed()
            for aid, typ, _eps, _src in (mappings.MAPPINGS.resolve_episode(tvdb_id=show["tvdbId"], season=0, episode=int(e.get("episodeNumber") or 0),
                                                                          media_type="show") or [])[:1]:
                a = animedb.by_id(anidb_id=aid) or {}
                if not speclinks.fits_length(aid, rt):
                    continue   # the list is wrong: a 2-minute short is no 90-minute film
                if (typ == "Episode" and str(a.get("type") or "").upper() in ("OVA", "ONA", "SPECIAL", "MOVIE")
                        and (int(a.get("episode_minutes") or 0) >= 10
                             or (0 < int(a.get("episodes") or 0) <= 2 and (rt == 0 or rt >= 5)))):   # not a 2-minute clip ('3DCG')
                    return True   # its own AniDB entry: a short one only when it is one or two episodes, not a series of shorts
        words = {w for n in [show.get("title")] + [x.get("title") for x in show.get("alternateTitles") or []]
                 for w in parser.norm_title(n or "").split() if len(w) >= 4}
        for a in animedb.lookup_title(t, limit=5) or []:
            if (str(a.get("type") or "").upper() in ("OVA", "ONA", "SPECIAL") and int(a.get("episode_minutes") or 0) >= 10
                    and 0 < int(a.get("episodes") or 0) <= 4 and words & set(parser.norm_title(a.get("title") or "").split())):
                return True
    except Exception:
        return False
    return False


def monitor_specials(dry=False):
    """Monitor the real specials (OVAs, OADs, movies, finales) of every monitored series, except films Radarr
    already has, and let Sonarr search a few of the newly monitored ones each run. -> (ok, message)"""
    if not config.ANIME_SONARR_URL:
        return False, "Sonarr not configured"
    _ensure_table()
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS specials_log (episode_id INTEGER PRIMARY KEY, series_id INTEGER, label TEXT, "
                  "monitored_at INTEGER, searched_at INTEGER, note TEXT)")
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() - _DAY))
    now = int(time.time())
    newly, in_radarr, examples, undo, films, n_partial = [], 0, [], [], [], 0
    judged_shows = 0
    with db.db_conn() as c:
        # each special is monitored once: one that was unmonitored later (a mislabelled release, your choice) stays so
        done_before = {r[0] for r in c.execute("SELECT episode_id FROM specials_log")}
        undone = {r[0] for r in c.execute("SELECT episode_id FROM specials_log WHERE note LIKE 'unmonitored again%'")}
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        if not s.get("monitored"):
            continue
        partial = partly_monitored(s)
        try:
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={s['id']}", timeout=60) or []
        except Exception:
            continue
        if partial:
            # some seasons are unmonitored because you already have good enough copies of them, not because you don't
            # want the rest of the show: specials you monitor here stay monitored. The app itself doesn't add any.
            continue
        if not dry and judged_shows < SPECIALS_JUDGE_PER_RUN:
            und = _judge_candidates(eps, today, s)
            if und:
                judged_shows += 1
                judge_short_specials(s, und)
                # specials this app turned on earlier that the judge now calls extras go off again
                undo += [e["id"] for e in eps if e["id"] in done_before and e.get("monitored") and not e.get("hasFile")
                         and _judged(e) == "skip" and not _overview_hint(e) and not _real_short_ova(e, s)]
        # turned on here because a list tied a short to a film's entry (Kuroko's 2-minute 'NG-Shuu 3 2')
        undo += [e["id"] for e in eps if e.get("seasonNumber") == 0 and e["id"] in done_before and e.get("monitored") and not e.get("hasFile") and e["id"] not in undone
                 and e["id"] not in undo and 0 < int(e.get("runtime") or 0) < 5 and not _special_wanted(e, today, s)]
        # what you never want goes off even when this app didn't turn it on, once: live action and cast shows by
        # their description. One you turn on again after that stays on
        undo += [e["id"] for e in eps if e.get("seasonNumber") == 0 and e.get("monitored") and not e.get("hasFile")
                 and e["id"] not in undone and e["id"] not in undo and _never_wanted(e, s)]
        ids = []
        for e in eps:
            if (e.get("seasonNumber") == 0 and e.get("monitored") and not e.get("hasFile") and e["id"] in done_before
                    and _special_in_radarr(e, s.get("title"))):
                undo.append(e["id"])   # monitored here earlier, but Radarr has this film: Sonarr would only duplicate it
                continue
            if (config.ANIME_RADARR_URL and e.get("seasonNumber") == 0 and not e.get("hasFile") and sum(1 for f in films if f.endswith("(added)")) < FILMS_TO_RADARR_PER_RUN
                    and (e.get("monitored") or (e["id"] not in done_before and _special_wanted(e, today, s)))):
                try:
                    r = route_film(s, e, dry)
                except Exception as ex:
                    r = None
                    print(f"[WARN] Films: {s.get('title')} S00E{e.get('episodeNumber')}: {str(ex)[:120]}")
                if r:
                    films.append(f"{s.get('title')}: {e.get('title')} ({ {'added': 'added', 'in_radarr': 'already in Radarr'}.get(r, 'already in your library')})")
                    done_before.add(e["id"])
                    continue
            # taken off by this app's older rules, and by today's the judge wants it ('Seitokai Yakuindomo' OADs): on again, once
            again = e["id"] in undone and _judged_by_now(e) and _judged(e) == "keep" and not _never_wanted(e, s)
            if e.get("seasonNumber") != 0 or e.get("monitored") or e.get("hasFile") or (e["id"] in done_before and not again) or not _special_wanted(e, today, s):
                continue
            if _special_in_radarr(e, s.get("title")):
                in_radarr += 1
                continue
            ids.append(e["id"])
            label = f"{s.get('title')} S00E{int(e['episodeNumber']):02d} '{(e.get('title') or '')[:50]}'"
            if len(examples) < 12:
                examples.append(label)
            newly.append((e["id"], s["id"], label))
        if ids and not dry:
            arrs.monitor(ids, True)
    if not dry and newly:
        with db.db_conn() as c:
            c.executemany("INSERT OR IGNORE INTO specials_log (episode_id, series_id, label, monitored_at) VALUES (?,?,?,?)",
                          [(i, sid, lb, now) for i, sid, lb in newly])
            c.executemany("UPDATE specials_log SET note='on again: wanted after all', searched_at=NULL WHERE episode_id=? AND note LIKE 'unmonitored again%'", [(i,) for i, _, _ in newly])
    if undo and not dry:
        arrs.monitor(undo, False)
        with db.db_conn() as c:
            c.executemany("INSERT OR IGNORE INTO specials_log (episode_id, monitored_at, searched_at) VALUES (?,?,?)", [(i, now, now) for i in undo])
            c.executemany("UPDATE specials_log SET note='unmonitored again (in Radarr, or an extra)' WHERE episode_id=?", [(i,) for i in undo])
    searched = 0
    if not dry:
        with db.db_conn() as c:
            todo = [r[0] for r in c.execute("SELECT episode_id FROM specials_log WHERE searched_at IS NULL ORDER BY monitored_at LIMIT ?", (SPECIAL_SEARCHES,))]
        if todo:
            http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": todo}, timeout=60)
            with db.db_conn() as c:
                c.executemany("UPDATE specials_log SET searched_at=? WHERE episode_id=?", [(now, i) for i in todo])
            searched = len(todo)
    msg = (f"Specials: {'would monitor' if dry else 'monitored'} {len(newly)} OVA/movie special(s)"
           + (f", skipped {in_radarr} already in Radarr" if in_radarr else "")
           + (f", unmonitored {len(undo) - n_partial} earlier one(s) that Radarr has or that are extras" if len(undo) > n_partial else "")
           + (f", took back {n_partial} in series you monitor only partly" if n_partial else "")
           + (f", added {sum(1 for f in films if f.endswith('(added)'))} film(s) to Radarr" if any(f.endswith("(added)") for f in films) else "")
           + (f", unmonitored {sum(1 for f in films if not f.endswith('(added)'))} film special(s) you already have (Radarr or your library)"
              if any(not f.endswith("(added)") for f in films) else "")
           + (f", Sonarr is searching {searched}" if searched else ""))
    config.diag_log("SPECIALS", msg + (" | e.g. " + " ; ".join(examples[:6]) if examples else "") + (" | films: " + " ; ".join(films[:10]) if films else ""))
    return True, msg


def _sonarr_maps_to(rel_title, series_id, ep_ids):
    try:
        p = http_pool.arr_req("sonarr", "GET", f"/api/v3/parse?title={urllib.parse.quote(rel_title)}", timeout=30) or {}
    except Exception:
        return False
    if int(((p.get("series") or {}).get("id")) or 0) != int(series_id):
        return False
    got = {int(e["id"]) for e in p.get("episodes") or [] if e.get("id")}
    return bool(got) and set(ep_ids) <= got


_RE_TECH = None


def _tech_tail(rel_title):
    """The quality/source/codec part of a release name (what custom formats score), without its show title."""
    import re
    global _RE_TECH
    if _RE_TECH is None:
        _RE_TECH = re.compile(r"(?i)\b(?:\d{3,4}p|2160p|4k|uhd|bd(?:rip)?|blu-?ray|remux|web(?:-?dl|rip)?|hdtv|dvd(?:rip)?|amzn|nf|cr|dsnp|"
                              r"hevc|x26[45]|h[ .]?26[45]|av1|10-?bit|8-?bit|hdr\d*|dv|flac|aac[\d.]*|ddp?[\d.]*|e?ac3|opus|truehd|dts[\w-]*|"
                              r"dual[ .-]?audio|multi(?:-?subs?)?|msubs|jpn|eng|v\d)\b")
    text = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", rel_title)   # dots between words go, "DDP2.0" / "H.264" stay
    return " ".join(dict.fromkeys(m.group(0) for m in _RE_TECH.finditer(text)))


def _clean_title(rel_title, show_title, season=None, episode=None):
    """The same release under a name Sonarr/Radarr can't misread: their own show title + SxxEyy (or year) + the
    original's group and quality tags."""
    grp = parser.parse_anime_filename(rel_title).get("group") or ""
    if _re.fullmatch(r"[0-9A-Fa-f]{8}", grp):
        # a CRC is no group: 'Netaro-Sword Art Online-S00E23-...-1DADB9E7' is Netaro's (Sonarr showed '1DADB9E7')
        m = _re.match(r"^\[?([A-Za-z0-9][\w.&]{1,24})\]?[\s.]*-", rel_title or "") or _re.search(r"-([A-Za-z][\w.&]{1,24})$", _RE_CRC.sub("", rel_title or "").strip(" -[]()"))
        grp = m.group(1) if m and not _re.fullmatch(r"[0-9A-Fa-f]{8}", m.group(1)) else ""
    num = (f"S{int(season):02d}E{int(episode):02d}" if episode is not None else f"S{int(season):02d}") if season is not None else ""
    parts = [f"[{grp}]" if grp else "", show_title, f"- {num} -" if num else "-", _tech_tail(rel_title)]
    return " ".join(x for x in parts if x).strip(" -")


def _sonarr_wanted():
    items = []
    for kind, path in (("missing", "/api/v3/wanted/missing"), ("cutoff", "/api/v3/wanted/cutoff")):
        page = 1
        while page <= 10:
            r = http_pool.arr_req("sonarr", "GET", f"{path}?page={page}&pageSize=500&monitored=true&includeSeries=true", timeout=60) or {}
            recs = r.get("records") or []
            items += [(kind, x) for x in recs]
            if len(recs) < 500:
                break
            page += 1
    return items


# '[01/37] - "....mkv.001"' is one part of a post; '[01+19] - ... .mkv.001' is a whole episode named after its first part:
# 130 of those are in the library
_RE_AUX_POST = _re.compile(r"\[\d+/\d+\].*\.(?:mkv|mp4|avi)\.\d{3}\b|\.(?:ass|srt|ssa|sup|idx|sub|nfo|par2|sfv|nzb|txt|jpe?g|png)\b[\"')\]]*\s*(?:yEnc)?\s*$|\[\d+/\d+\]\s*-\s*\"[^\"]*\.(?:ass|srt|ssa|sup|nfo|par2|sfv)\"", _re.I)
_RE_PROMO = _re.compile(r"\b(?:trailers?|teasers?|gag\s*sub|PV\d*|CM\d*|promo(?:tional)?\s+video|preview)\b", _re.I)


# 'Tokyo Revengers S04E13 1080p UNCENSORED ... (Dual-Audio, Multi-Subs).exe': a program, 960 MB of it
_RE_PROGRAM = _re.compile(r"\.(?:exe|scr|bat|msi|lnk|ps1|vbs|apk)[\"')\]]*\s*$", _re.I)


# 'codex-danganronpa.another.episode.ultra.despair.girls': the PC game, a 17 GB disc image, went in as the special 'Ultra Despair Girls'
_RE_GAME = _re.compile(r"^(?:codex|skidrow|reloaded|plaza|hoodlum|cpy|empress|flt|tenoke|rune|tinyiso|darksiders|razor1911|simplex|prophet)-|"
                       r"-(?:codex|skidrow|reloaded|plaza|hoodlum|cpy|empress|flt|tenoke|rune|tinyiso|darksiders|razor1911|simplex|gog|dodi|fitgirl)\s*$|"
                       r"\b(?:fitgirl|dodi)[\s._-]*repack|\b(?:PS[345P]|PSVITA|NSW|XBOX\w*|3DS)\b[\s._-]*(?:rip|iso|pkg|-)", _re.I)


def _not_a_video(t, wanted_titles=""):
    """Releases that are no episode at all: a usenet post of one subtitle file ('[DmonHiro] Dr.Stone - Stone Wars
    [1/9] - "00 - Eve Of The Battle.ass"'), a disc image Sonarr can't import ('...Take.Off.S01.1080p.JPN.Blu-ray.AVC.
    LPCM': 108 GB), or a trailer / joke-subbed promo ('Grandizer vs Great Mazinger (Trailer, Gag Sub)') unless the
    wanted special itself is a trailer or PV. -> bool"""
    if _RE_AUX_POST.search(t or "") or _RE_DISC.search(t or "") or _RE_CAM.search(t or "") or _RE_PROGRAM.search(t or "") or _RE_GAME.search((t or "").strip()):
        return True
    return bool(_RE_PROMO.search(t or "")) and not _RE_PROMO.search(wanted_titles or "")


_RE_CRC = _re.compile(r"[\[(]([0-9A-Fa-f]{8})[\])]")


def _norm_rel(t):
    return _re.sub(r"[\W_]+", " ", (t or "").lower()).strip()


def _utc(stamp):
    """Sonarr/Radarr's UTC time stamp -> epoch seconds. (Going through local time was an hour off in summer.)"""
    return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))


def _moved_crcs():
    with db.db_conn() as c:
        rows = c.execute("SELECT actual_label FROM arr_audits WHERE status='remapped' AND actual_label LIKE '%Pre-import:%'").fetchall()
    return {"crc:" + m.upper() for (t,) in rows for m in _RE_CRC.findall(t.split("Pre-import:")[-1])}


def _imported_titles(sid):
    """Release titles already imported into this show (Sonarr history, recent first). Grabbing one again for its
    'missing' episodes re-imports files that were moved where they belong: the DragsterPS 'Saint Seiya S02' pack is
    1986 episodes 16-41, remapped to S01, and was grabbed again for the Asgard season. -> set of normalised titles"""
    def _load():
        try:
            h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={int(sid)}", timeout=60) or []
        except Exception:   # once more: without this list a pack used before is grabbed again
            time.sleep(3)
            h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={int(sid)}", timeout=120) or []
        h = h.get("records", []) if isinstance(h, dict) else h
        imported = {x.get("downloadId") for x in h if x.get("eventType") == "downloadFolderImported" and x.get("downloadId")}
        used = [x.get("sourceTitle") or "" for x in h if x.get("eventType") == "downloadFailed"
                or (x.get("eventType") == "grabbed" and x.get("downloadId") in imported)]
        out = {_norm_rel(t) for t in used}
        # the file's CRC too: a release sent under a cleaned-up name ('[Erai-raws] given - S00E04 - 1080p][36E2EAA7]')
        # is the same incomplete usenet post as '[Erai-raws] Given - Uragawa no Sonzai [1080p][36E2EAA7]'
        # ...but not the CRC of a copy that was only marked failed because it sat in the wrong slot (the Arr Guard's
        # delete marks it 'Manually marked as failed'): the file is fine, just numbered as another special. Netaro's
        # dual-audio 'Alicization 18.5 Recollection' is numbered S00E23 and belongs in S00E24
        broken = [x.get("sourceTitle") or "" for x in h if not (x.get("eventType") == "downloadFailed"
                  and "manually marked" in str((x.get("data") or {}).get("message") or "").lower())
                  and (x.get("eventType") == "downloadFailed" or (x.get("eventType") == "grabbed" and x.get("downloadId") in imported))]
        out |= {"crc:" + m.upper() for t in broken for m in _RE_CRC.findall(t)}
        # and of files the Arr Guard moved to the episode they really are: they are in the library ('Seitokai Yakuindomo Bleep -
        # 14 [FF1230AB]', moved from S00E10 to S00E09, was fetched for S00E10 again under another name)
        return out | _moved_crcs()
    try:
        return config.ttl_cached(f"imported_titles:{int(sid)}", 600, _load)
    except Exception as ex:
        print(f"[WARN] Import history of series {sid} unavailable: {str(ex)[:120]}")
        return set()   # not cached: asked again next time


MISNUMBERED_MIN = 3


# without subtitles: 'Lilith-Raws', 'NanakoRaws'. Erai-raws has them, for all its name
_RE_RAWS = _re.compile(r"(?i:(?<!erai-)(?<!erai )\braws?\b)|[a-z]Raws\b")
_RE_NUMBERED_TITLE = _re.compile(r"\b(?:season|staffel|saison|sezon|temporada|series|part|cour|stage|ova|ovas|oad|ona|movie|specials?|final|second|third|fourth|ii|iii|iv|"
                                 r"s\d+|\d+(?:st|nd|rd|th)|\d+(?:ki|wei))\b|\b\d{1,2}$")   # 'Hidamari Sketch x 365' is a title


def _single_as_pack(r, size_sn):
    """'Souten No Ken S2 Death Sentence! The Fallen Palm' names a season and no number, but it is one episode: too small to hold
    the season in any codec. -> bool"""
    t = r.get("title") or ""
    return bool(size_sn >= 6 and int(r.get("size") or 0) and _RE_SEASON_ONLY.search(t) and parser.parse_anime_filename(t)["episode"] is None
                and not _episode_range(t) and int(r["size"]) / size_sn < 30e6)


def _title_of_its_own(n):
    """A name that can't be read as the show plus an episode number: 'darker than black 2' would make episode 2 of season 1
    look like season 2. Short or numbered names are left to the ordinary rules. -> bool"""
    return len(n.split()) >= 2 and len(n) >= 10 and not _RE_NUMBERED_TITLE.search(n)


def _season_entry(ser, sn, known):
    """No mapping list knows Getter Robo's seasons 2 to 4: AniDB has 'Getter Robo G' (39 episodes from May 15, 1975) as an
    anime of its own (and 'Tenchi Muyou! GXP: Paradise Shidou-hen', an OVA of 6, is GXP's season 2). The one entry with the show's name, as many episodes as the season and the same first day (a week
    either way). -> AniDB id or None"""
    eps = [e for e in config.ttl_cached(f"sonarr_eps:{int(ser['id'])}", 600, lambda: http_pool.arr_req(
        "sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or []) if int(e.get("seasonNumber") or 0) == sn]
    first = next((e.get("airDate") for e in eps if int(e.get("episodeNumber") or 0) == 1), None)
    if not first or len(eps) < 2:
        return None
    from . import animedb
    day, out = lambda d: calendar.timegm(time.strptime(d[:10], "%Y-%m-%d")) / _DAY, set()
    for x in animedb.longer_titles(_re.sub(r"\s*\(\d{4}\)\s*$", "", ser.get("title") or "")):
        if x.get("type") in ("TV", "OVA", "ONA") and x.get("anidb_id") and int(x["anidb_id"]) not in known and int(x.get("episodes") or 0) == len(eps) and abs(int(x.get("year") or 0) - int(first[:4])) <= 1:
            air = (http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(x['anidb_id'])}", timeout=15) or {}).get("AirDate")
            if air and abs(day(air) - day(first)) <= 7:
                out.add(int(x["anidb_id"]))
    return out.pop() if len(out) == 1 else None


def own_entries(tvdb):
    """The seasons of a show that no mapping list knows and AniDB has as an anime of their own. -> {AniDB id: season}"""
    def _load():
        ser = next((x for x in clients.sonarr_series_list() if int(x.get("tvdbId") or 0) == int(tvdb)), None)
        if not ser:
            return {}
        mappings.MAPPINGS.refresh_if_needed()
        hits = {sn: {int(h[0]) for h in mappings.MAPPINGS.resolve_episode(tvdb_id=int(tvdb), season=sn, episode=1, media_type="show") or []}
                for sn in sorted({int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []} - {0})}
        known = {a for v in hits.values() for a in v}
        return {a: sn for a, sn in ((_season_entry(ser, sn, known), sn) for sn, v in hits.items() if not v and known) if a}
    try:
        return config.ttl_cached(f"own_entries:{int(tvdb)}", 86400, _load)
    except Exception as ex:
        print(f"[WARN] Seasons of TVDB {tvdb} that are an anime of their own: {str(ex)[:100]}")
        return {}


def _scene_titles(ser):
    """Sonarr's own list says which season a title is used for: 'Re Hamatora' is season 2's, 'Hidamari Sketch x 365' too. A title
    used for two seasons, or for the first, says nothing. -> {normalised title: season}"""
    have, out = {int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []}, {}
    for a in [{"title": ser.get("title"), "sceneSeasonNumber": 1}] + list(ser.get("alternateTitles") or []):
        n = parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", a.get("title") or ""))
        sn = a.get("sceneSeasonNumber") if a.get("sceneSeasonNumber") not in (None, -1) else a.get("seasonNumber")
        if n:
            out.setdefault(n, set()).add(int(sn) if sn not in (None, -1) else 0)
    return {n: next(iter(v)) for n, v in out.items() if len(v) == 1 and next(iter(v)) > 1 and next(iter(v)) in have}


def _season_titles(ser):
    """Titles that belong to one season only: AniDB has 'Kinnikuman: Scramble for the Throne' (1991) as an anime of its
    own, TheTVDB as Kinnikuman's season 2. A season counts when its first episode is an AniDB entry's episode 1 and that
    entry isn't season 1's. -> {normalised title: season}"""
    tvdb = int((ser or {}).get("tvdbId") or 0)
    if not tvdb:
        return {}
    def _load():
        try:
            mappings.MAPPINGS.refresh_if_needed()
            entry = {}
            for sn in sorted({int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []} - {0}):
                hit = {(int(h[0]), int(h[2][0])) for h in mappings.MAPPINGS.resolve_episode(tvdb_id=tvdb, season=sn, episode=1, media_type="show") or []
                       if h[1] == "Episode" and h[2]}
                if len(hit) == 1:
                    entry[sn] = next(iter(hit))
                elif not hit and entry:
                    aid = _season_entry(ser, sn, {e[0] for e in entry.values()})
                    if aid:
                        entry[sn] = (aid, 1)
            scene = _scene_titles(ser)
            base = {parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or []]} - set(scene)
            names = {}
            for sn, (aid, first) in entry.items():
                from . import animedb
                a = animedb.by_id(anidb_id=aid) or {}   # 'Hidamari Sketch x 365' is a synonym there, AniDB says 'x San Roku Go'
                own = {a.get("title") or ""} | set(a.get("synonyms") or [])
                try:
                    a = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{aid}", timeout=15) or {}
                    own |= {x.get("Name") or "" for x in a.get("Titles") or []} | {a.get("Title") or ""}
                except Exception:
                    pass   # Shoko only knows anime you have or had
                for t in own:
                    n = parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", t))
                    if n and not _re.search("[☆★♡♥]", t):   # 'Hidamari Sketch x ☆☆☆' would be 'Hidamari Sketch x'
                        names.setdefault(n, set()).add((sn, first))
            many = len({e[0] for e in entry.values()}) == len(entry)   # two seasons of one entry: its name says neither
            mine = {n: next(iter(v))[0] for n, v in names.items()
                    if many and len(v) == 1 and next(iter(v))[1] == 1 and next(iter(v))[0] != min(entry) and n not in base}
            mine = {n: sn for n, sn in mine.items() if scene.get(n, sn) == sn}
            return _short_ova(_clear_titles(dict(scene, **mine)), base)
        except Exception as ex:
            print(f"[WARN] Season titles of '{ser.get('title')}': {str(ex)[:100]}")
            return {}
    return config.ttl_cached(f"season_titles:{tvdb}", 86400, _load)


def _short_vowels(n):
    """Long vowels as releases write them: AniDB's 'Getter Robo Gou' is '[LonelyChaser] Getter Robo Go - 23', 'Yuusha' is
    'Yusha', 'Toukyuuji' is 'Tokyuji'. Used on both sides of a comparison. -> name"""
    return _re.sub(r"uu", "u", _re.sub(r"o[uo](?=[bcdfghjkmnprstwyz]|\b)", "o", str(n or "")))


def _clear_titles(names):
    """Names that can't be read as the show plus a number. One ending in 'Final' counts when the rest is another season's own
    title: 'Greed Island Final' (season 4) next to 'Greed Island' (season 3). -> {name: season}"""
    ok = {n: sn for n, sn in names.items() if _title_of_its_own(n)}
    return dict(ok, **{n: sn for n, sn in names.items() if n.endswith(" final") and ok.get(n[:-6], sn) != sn})


def _short_ova(names, base=()):
    """'Hunter x Hunter: Original Video Animation' is released as 'Hunter x Hunter OVA - 01'. -> names with that too"""
    out = dict(names)
    for n, sn in names.items():
        short = n.replace("original video animation", "ova")
        if short != n and len(short.split()) >= 3 and short not in base:
            out.setdefault(short, sn)
    for n, sn in list(out.items()):
        short = _short_vowels(n)
        if short != n and len(short.split()) >= 2 and len(short) >= 10 and short not in base and out.get(short, sn) == sn:
            out[short] = sn
    return out


def _numbered_title_season(t, ser):
    """The season whose own title ends in a number, when an episode number follows it: '[Rodododgy] Digimon Adventure 02 - 07' is
    episode 7 of 'Digimon Adventure 02' (season 2), and it became S01E06, whose number counted through is 7. -> season or None"""
    p = parser.parse_anime_filename(_re.sub(r"(?i)(?<=\d)v\d\b", "", str(t or "")))
    said = parser.norm_title(p.get("title") or "")
    if p.get("episode") is None or p.get("season") is not None or not _re.search(r"[a-z].*\s\d{1,2}$", said):
        return None
    sns = {int(a.get("sceneSeasonNumber") or a.get("seasonNumber") or 0) for a in (ser or {}).get("alternateTitles") or [] if parser.norm_title(a.get("title") or "") == said}
    return sns.pop() if len(sns) == 1 and max(sns) > 0 else None


def _own_title_season(t, ser):
    """The season a release's name says by its own title: 'Kinnikuman Scramble for The Throne 05' -> 2, else None"""
    numbered = _numbered_title_season(t, ser)
    if numbered:
        return numbered
    names = _season_titles(ser)
    if not names:
        return None
    flat = _re.sub(r"\[[^\]]*\]", " ", str(t or "")).replace("_", " ")
    if _re.search(r"\bS\d{1,2}E\d+\b", flat, _re.I):
        return None   # it gives a season number itself
    # an indexer writes its own 'S01' into the name: 'Star Blazers S01  - The Bolar Wars 1-25' is season 3
    flat = _re.sub(r"\bS\d{1,2}\b\s*(?:-\s)?", " ", flat, flags=_re.I)
    if _re.search(r"\bOVA\s+\d(?:\s+-\s+\d{2}\b|\s*$)", flat, _re.I):
        return None   # 'Hunter X Hunter OVA 2 - 08': the second OVA series, not the one called 'OVA'
    n = parser.norm_title(_re.sub(r"\([^)]*\)", " ", flat.replace(".", " ")))
    # the longest title counts, and a word that makes it the next anime ends it: 'Greed Island Final' (season 4) was
    # taken for 'Greed Island' (season 3)
    fits = [name for name in names if n == name or (n.startswith(name + " ") and n[len(name) + 1:].split()[0] not in _SEQUEL_WORDS)]
    if not fits and not str(t or "").lstrip().startswith("[") and " " in n:   # a group without brackets: 'Lulu My Teen Romantic Comedy SNAFU TOO! - 01'
        n = n.split(" ", 1)[1]
        fits = [name for name in names if len(name.split()) >= 3 and n.startswith(name + " ") and n[len(name) + 1:].split()[0] not in _SEQUEL_WORDS]
    top = max(map(len, fits), default=0)
    hit = {names[x] for x in fits if len(x) == top}
    own, num = next(iter(hit)) if len(hit) == 1 else None, _own_title_number(t)
    try:
        size = _season_size(ser["id"], own) if own and num and ser.get("id") else 0
    except Exception:
        size = 0
    if size and num[0] > size:
        return None   # 'Ghost in the Shell SAC_2045 - 14' counts on into the next season
    return own


_SEQUEL_WORDS = {"final", "finale", "kanketsuhen", "zoku", "ii", "iii", "iv", "2nd", "3rd", "second", "third", "after", "next", "encore", "movie", "gekijouban"}


def _own_title_number(t):
    """(first, last) of the episodes such a release names, or None: 'Throne 05[x265-...]', 'Episodes 1-20 (v2 Batch)'"""
    flat = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(t or "")).replace("_", " ").replace(".", " ")
    flat = _re.sub(r"(?i)\bseason\s*\d{1,2}\b", " ", flat)
    rng = _episode_range(flat)
    if rng:
        return rng
    flat = _re.sub(r"\b(?:x26[45]|h ?26[45]|\d{3,4}p|(?:8|10) ?bits?|(?:mkv|mp4|avi)\b)", " ", flat, flags=_re.I)
    nums = _re.findall(r"(?<![\w])0*(\d{1,3})(?:v\d)?(?=\s|$)", flat)
    return (int(nums[0]), int(nums[0])) if len(nums) == 1 and int(nums[0]) else None


def _own_title_picks(res, sn, missing, all_eps, ser, clean, guard_ok, max_gb):
    """Releases named by the season's own title, counted from its episode 1, for the open episodes: packs that fill the
    most first, then single episodes. -> [(release, [episode ids])]"""
    by_no = {int(e.get("episodeNumber") or 0): e for e in all_eps if int(e.get("seasonNumber") or 0) == sn}
    cands = []
    for r in res:
        t = r.get("title") or ""
        if _own_title_season(t, ser) != sn or _foreign_only(t) or _RE_RAWS.search(t):
            continue
        # 'Getter Robo G  Season 1 [H264]': all of it, counted from 1 (BakaBT's titles get a 'Season 1' from Prowlarr)
        num = (1, max(by_no or [0])) if r.get("fullSeason") and _re.search(r"\bSeason 1\b(?!\d)", t, _re.I) else _own_title_number(t)
        if not num or num[1] not in by_no or int(r.get("size") or 0) < 40e6 * (num[1] - num[0] + 1) or int(r.get("size") or 0) / 1e9 > max_gb:
            continue
        rej = [x for x in _reasons(r, pack=True) if not _re.search(r"episode wasn't requested|wrong season|unknown|unable to identify|not wanted in|existing file|smaller than minimum", x or "", _re.I)]
        if int(r.get("customFormatScore") or 0) < 0 or any(not _RE_CF_MIN.search(x or "") for x in rej):
            continue
        cands.append((r, num))
    out, left = [], set(missing)
    while cands:
        gain = lambda c: len(left & set(range(c[1][0], c[1][1] + 1)))
        best = max(cands, key=lambda c: (gain(c),) + _any_rank(c[0]))
        cands.remove(best)
        nums = left & set(range(best[1][0], best[1][1] + 1))
        if not nums:
            break
        if not guard_ok(best[0], nums):
            continue
        out.append((best[0], [int(by_no[n]["id"]) for n in sorted(nums)]))
        left -= nums
    return out


def _number_own_title(items, eps, ser):
    """The files of such a release: Sonarr reads 'Scramble for The Throne 05' as season 1 episode 5. When every video
    says that season by its title and one number, that is the season's episode. -> bool"""
    sns = {int(e.get("seasonNumber") or 0) for e in eps.values()}
    vids = [i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO) and int(i.get("size") or 0) > 40e6]
    if len(sns) != 1 or not vids:
        return False
    sn, by_no, got = next(iter(sns)), {int(e.get("episodeNumber") or 0): (i, e) for i, e in eps.items()}, []
    for v in vids:
        name = os.path.splitext(os.path.basename(str(v["path"])))[0]
        num = _own_title_number(name)
        if _own_title_season(name, ser) != sn or not num or num[0] != num[1]:
            return False
        got.append(num[0])
    if len(set(got)) != len(got):
        return False
    for v, n in zip(vids, got):
        i, e = by_no.get(n, (None, None))
        v["episodes"] = [{"id": i, "seasonNumber": sn, "episodeNumber": n, "hasFile": e.get("hasFile"), "monitored": e.get("monitored", True)}] if i else []
        v["rejections"] = [] if i else [{"reason": "Existing file on disk: not one of the episodes this was grabbed for"}]
    return True


def _misnumbered(t, series, sn):
    """A group whose season numbers aren't TVDB's for this show: the DragsterPS 'Saint Seiya S02' files are 1986
    episodes 16-41 and its 'S03E01' is episode 32, so 16 of them were removed from the Asgard season as second copies
    of S01, and the Hunter then took S03E01 and S03E02 from it. Once MISNUMBERED_MIN of a group's files were removed
    from one season of a show as copies of other episodes, that season and every later one is skipped for the group
    (earlier seasons still count: the numbering drifts from there on). -> bool"""
    sid = int(series.get("id") or 0)
    if not sid or not sn or int(sn) < 1:
        return False
    def _load():
        path = series.get("path") or (http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}).get("path") or ""
        folder = os.path.basename(path.rstrip("/"))
        if not folder:
            return {}
        with db.db_conn() as c:
            rows = [r[0] for r in c.execute("SELECT DISTINCT path FROM delete_log WHERE arr='sonarr' AND ts > ? AND path LIKE ? "
                                            "AND (caller LIKE '%shoko_release_pass%' OR caller LIKE '%auto_guard%')",
                                            (int(time.time()) - 365 * _DAY, "%/" + folder.replace("%", "").replace("_", "%") + "/%"))]
        return _misnumbered_groups(rows)
    try:
        bad = config.ttl_cached(f"misnumbered:{sid}", 600, _load)
    except Exception:
        return False
    return any(int(sn) >= first and _re.search(rf"(?<![A-Za-z0-9]){_re.escape(g)}(?![A-Za-z0-9])", t or "", _re.I) for g, first in bad.items())


def _misnumbered_groups(paths):
    """Removed files' paths -> {group: first season MISNUMBERED_MIN or more of its files were removed from}"""
    n = {}
    for p in paths:
        m = _re.search(r" - S(\d{2})E(\d{2,4})\b.*-([^\s\]\-]{3,})\.\w{2,4}$", os.path.basename(p or ""))
        if m and int(m.group(1)) > 0:
            n.setdefault((m.group(3), int(m.group(1))), set()).add(m.group(2))
    out = {}
    for (g, sn), eps in sorted(n.items(), key=lambda x: x[0][1]):
        if len(eps) >= MISNUMBERED_MIN:
            out.setdefault(g, sn)
    return out


_RE_S00 = _re.compile(r"\bS00E\d{1,3}\b|\b(?:special|OVA|OAD|ONA|movie|film|recap|picture\s+drama)\b", _re.I)


def _numbered_elsewhere(t, ep):
    """It carries an episode number that is neither 1, the special's own, nor in its title: 'Saiki Kusuo no Sainan - Shidou
    Hen - 06' is episode 6 of the 2019 series, not the special 'Saiki Kusuo no Sainan ONA' of 2013. -> bool"""
    n = parser.parse_anime_filename(t or "").get("episode")
    if not n or _RE_S00.search(_re.sub(r"(?i)\b(?!S00E)\w+", " ", t or "")):
        return False
    words = set(parser.norm_title(ep.get("title") or "").split())   # every word, 'ONA' too
    if len(words) >= 3 and words <= set(parser.norm_title(_re.sub(r"\[[^\]]*\]", " ", t.replace("[", " [").replace("]", "] "))).split()):
        return False   # the whole title is there: 'Gurren Lagann 06 - There are Some Things I Just Have to See!!'
    return int(n) not in {1, int(ep.get("episodeNumber") or 0)} | {int(x) for x in _re.findall(r"\d+", ep.get("title") or "")}


def _titled_as_another(t, ep, specials, show_title):
    """Its number says this special and its title says another one: 'One-Punch.Man.S00E03.The.Overly-Complicated.Ninja' went
    to special 3 and to special 4, whose title it is. Numbers differ between lists, the title counts. -> bool"""
    named = bool(parser.norm_title(show_title)) and parser.norm_title(show_title) in parser.norm_title(t)
    return not _special_match(t, ep, named, show_title) and any(
        _special_match(t, sp, named, show_title) for sp in specials if int(sp.get("id") or 0) != int(ep.get("id") or 0))


_RE_RECAP = _re.compile(r"\b(?:recap|digest|summary|highlights?|compilation|soushuuhen|omnibus)\b", _re.I)


def _no_recap(t, special_title):
    """A recap special and a release that says nothing of a recap: 'Clear Card Arc: Recap' was sent the whole 'Clear Card
    Arc' twice, 15 GB each. -> bool"""
    return bool(_RE_RECAP.search(special_title or "")) and not _RE_RECAP.search(_re.sub(r"[._]", " ", t or "")) and not _RE_S00.search(t or "")


def _title_only_in_front(t, ep):
    """'Star.Blazers.2199.Space.Battleship.Yamato.2202.Warriors.of.Love.S02E13' carries the special's title only as the show's
    name, in front of a regular number: it is season 2's episode 13. Behind the number it would name the special
    ('Scissor.Seven.S01E12.King.of.Chicken.Part.I'). -> bool"""
    m = _re.search(r"\bS(\d{1,2})\s?E\d{1,4}\b", t or "", _re.I)
    want = [w for w in parser.norm_title(ep.get("title") or "").split() if len(w) >= 4]
    if not m or int(m[1]) == 0 or not want:
        return False
    front, back = parser.norm_title(t[:m.start()].replace(".", " ")).split(), parser.norm_title(t[m.end():].replace(".", " ")).split()
    return sum(w in front for w in want) >= 0.7 * len(want) and not any(w in back for w in want)


def _special_release_ok(t, ep, specials, show_title):
    """Sonarr's mapping of a release onto a special (S00) is trusted only when the release says it is one (S00E10,
    'OVA', 'Special', 'Movie') or names this special by its title: '[Exiled-Destiny].Hell.Girl.Three.Vessels.Ep10'
    is season 3's episode 10, not Hell Girl S00E10. -> bool"""
    if _RE_REGULAR_EP.search(t or "") and not _RE_S00.search(t or "") and not _titled_despite_number(t, ep, show_title):
        return False
    if not _RE_S00.search(t or "") and _title_only_in_front(t, ep):
        return False
    named = parser.norm_title(show_title) and parser.norm_title(show_title) in parser.norm_title(t)
    return bool(_RE_S00.search(t or "")) or (_special_match(t, ep, bool(named), show_title)
                                             and _the_only_special(t, ep, specials, bool(named), show_title))


def _fit_release(t, series, sn, years=()):
    """Sonarr's mapping alone isn't enough for a next-best grab: 'Saint.Seiya.Omega.S02.MULTi' (2012, French) was
    mapped to Saint Seiya S02 (the 1988 Asgard arc). The release must not be named for another anime, another
    anime of the franchise for a regular season, made only for other-language viewers, or no episode at all."""
    if _not_a_video(t) or _foreign_only(t) or _bundle(t):
        return False
    if series.get("id"):
        done = _imported_titles(series["id"])
        if _norm_rel(t) in done or any("crc:" + m.upper() in done for m in _RE_CRC.findall(t)):
            return False
    if sn and sn > 0 and (_named_for_another(t, series, years) or _other_anime(t, series, sn)):
        return False
    return True


_RE_SP_KIND = _re.compile(r"\b(?:OVA|OAD|ONA|specials?|the\s+movie|movie|film)\b", _re.I)


def _special_query(title):
    """The words to search a special by. The type word goes: indexers match every word, and releases rarely carry
    the one Sonarr's title has ('Given OVA: Uragawa no Sonzai' is posted as 'Given Uragawa no Sonzai - 1080p WEB
    x264 -NanDesuKa', so only Erai's broken post was ever found). -> query string"""
    q = _re.sub(r"[^\w\s]", " ", title or "")
    short = _re.sub(r"\s+", " ", _RE_SP_KIND.sub(" ", q)).strip()
    return short if len(short.split()) >= 2 else _re.sub(r"\s+", " ", q).strip()


def _other_season_anime(t, series, sn, cache):
    key = (t, sn)
    if key not in cache:
        try:
            cache[key] = bool(sn) and _other_anime(t, series, int(sn))
        except Exception:
            cache[key] = False
    return cache[key]


def _missing_first(order, missing):
    """Four shows with something missing for each show that only has upgrades: 1,300 possible upgrades took more than half
    of every run's searches while episodes you don't have waited. -> the same shows in a new order"""
    gaps, rest, out = [x for x in order if missing(x)], [x for x in order if not missing(x)], []
    while gaps or rest:
        out += gaps[:4] + rest[:1]
        gaps, rest = gaps[4:], rest[1:]
    return out


def hunt_sonarr(budget, now, report):
    queued = set()
    try:
        q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=1000", timeout=60) or {}
        queued = {int(x["episodeId"]) for x in (q.get("records") or []) if x.get("episodeId")}
    except Exception:
        pass
    cutoff_dt = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - _DAY))
    by_series, rows = {}, _log_rows()
    for kind, ep in _sonarr_wanted():
        if kind == "cutoff" and audit.protected_show((ep.get("series") or {}).get("tvdbId")):
            continue   # a show whose files stay as they are: no upgrades
        if not ep.get("monitored") or int(ep["id"]) in queued or not ep.get("airDateUtc") or ep["airDateUtc"] > cutoff_dt:
            continue
        if not _due(f"sonarr:ep:{ep['id']}", now, missing=kind == "missing", rows=rows):
            continue
        by_series.setdefault(int(ep["seriesId"]), []).append((kind, ep))
    # a show whose sent download failed goes first (a copy is known to exist: The Tatami Galaxy's film waited a run
    # behind never-hunted shows); then oldest hunted first, so every series gets its turn
    def _turn_of(sid):
        logged = [rows.get(f"sonarr:ep:{e['id']}") for _, e in by_series[sid]]
        retry = any(r and r["pushed_at"] and now - int(r["pushed_at"]) < 3 * _DAY for r in logged)   # sent recently yet due again
        # then a show just added, with nothing of it yet (Mermaid Melody, 91 episodes, waited behind 200 never-hunted specials)
        whole = not any(logged) and any(int(e.get("seasonNumber") or 0) > 0 for _, e in by_series[sid]) and len(logged) > 1
        # never looked for comes before looked for: Sonarr lists the newest first, and 98 specials of the oldest shows (Guyver,
        # Sailor Moon, Dunbine) stood last in every run for two weeks
        return not retry, not whole, min(int(r["last_hunt"] or 0) if r else -1 for r in logged)
    order = _missing_first(sorted(by_series, key=_turn_of), lambda sid: any(k == "missing" for k, _ in by_series[sid]))
    lib = audit._sonarr_title_library()
    for sid in order:
        if budget <= 0:
            break
        eps = by_series[sid]
        series = eps[0][1].get("series") or {}
        title = series.get("title") or ""
        if owned_outside_arr(series):
            for _, ep in eps:
                _log(f"sonarr:ep:{ep['id']}", title, now, None, "in your library outside Sonarr (Shoko has it)")
            report.setdefault("owned_outside", []).append(title)
            continue
        tgt = lib.get(title) or {"title": title, "alt_titles": [], "tvdb_id": series.get("tvdbId")}
        names = _queries([title] + _main_titles(tvdb_id=series.get("tvdbId")))
        results = []
        for qn in names:
            if budget <= 0:
                break
            budget -= 1
            try:
                results += _prowlarr_search(qn)
            except Exception as ex:
                report["errors"].append(f"Prowlarr search '{qn}': {str(ex)[:80]}")
        # specials are released under their own title: search a few of them by it
        n_sp, left_out = 0, set()
        for kind, ep in sorted(eps, key=lambda x: _turn(f"sonarr:ep:{x[1]['id']}")):
            if ep.get("seasonNumber") == 0 and kind == "missing" and len(_special_words(ep, title)) >= 2:
                if n_sp >= SPECIAL_QUERIES or budget <= 0:
                    left_out.add(int(ep["id"]))   # its turn comes next run: it is not marked as looked for
                    continue
                n_sp += 1
                budget -= 1
                qn = _special_query(ep.get("title"))
                try:
                    results += _prowlarr_search(qn)
                    names = names + [qn]
                except Exception as ex:
                    report["errors"].append(f"Prowlarr search '{qn}': {str(ex)[:80]}")
        seen, mine, usable, other_show = set(), [], [], set()
        done_titles = _imported_titles(sid)
        sp_titles = " ".join(str(e.get("title") or "") for _, e in eps)
        for r in results:
            t = r.get("title") or ""
            if not t or t in seen or not (r.get("downloadUrl") or r.get("magnetUrl")) or _RE_SUBS_ONLY.search(t):
                continue
            seen.add(t)
            if (_not_a_video(t, sp_titles) or _norm_rel(t) in done_titles
                    or any("crc:" + m.upper() in done_titles for m in _RE_CRC.findall(t))):
                continue   # (or already imported into this show once: its files went where they belong)
            usable.append(r)
            if (audit.release_title_score(t, tgt) or 0) >= 0.5:
                mine.append(r)
                if _named_for_another(t, series) or _other_anime(t, series):
                    # another anime of the franchise ('Getter.Robo.Arc.-.S01E13' for 1974 Getter Robo S01E13): never
                    # a regular episode of this show. Specials keep it: crossovers are their own AniDB entries
                    # ('Great Mazinger vs. Getter Robo' is Getter Robo S00E02)
                    other_show.add(id(r))
        mine_ids = {id(r) for r in mine}
        specials = []
        if any(e.get("seasonNumber") == 0 for _, e in eps):
            try:
                specials = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=30) or []
                            if e.get("seasonNumber") == 0]
            except Exception:
                specials = [e for _, e in eps if e.get("seasonNumber") == 0]
        seadex = _seadex_groups(tvdb_id=series.get("tvdbId"))
        report["searched"].append(title)
        covered, _oa_cache = set(), {}
        for kind, ep in eps:
            if int(ep["id"]) in covered:
                continue
            key = f"sonarr:ep:{ep['id']}"
            label = f"{title} S{int(ep['seasonNumber']):02d}E{int(ep['episodeNumber']):02d}" + (" (upgrade)" if kind == "cutoff" else "")
            special = ep.get("seasonNumber") == 0
            by_title = set()
            if special:
                # specials: by their own numbering (S00E03, an S00 pack) or by their title. A release whose title
                # matches more than one special of the series is a pack or ambiguous: Sonarr must map it itself.
                show_titles = [title] + [a.get("title") for a in series.get("alternateTitles") or []]
                by_title = {id(r) for r in usable if _special_match(r["title"], ep, id(r) in mine_ids, title) and not _numbered_elsewhere(r["title"], ep) and not _only_the_show(r["title"], ep, show_titles)
                            and _the_only_special(r["title"], ep, specials, id(r) in mine_ids, title)}
                # by numbering (S00E06) only when the release is named for this show itself: '[hchcsen].Mobile.Suit.
                # Gundam-san.S00E06' is Gundam-san's special 6, not Mobile Suit Gundam's 'The Impression of First Gundam'
                # never by an absolute number alone: TVDB gives Iron-Blooded Orphans' 83-minute 'Urdr-Hunt' special the
                # absolute number 26, and '[HorribleSubs] ... Iron-Blooded Orphans - 26' (season 2 episode 1) was sent for it
                pool = ([r for r in mine if _covers(r["title"], ep) and not _titled_as_another(r["title"], ep, specials, title) and id(r) not in other_show and _names_exactly(r["title"], tgt)
                         and _special_release_ok(r["title"], ep, specials, title)]
                        + [r for r in usable if id(r) in by_title])
            else:
                # and not another anime that TVDB files as a later season of this series: '[HorribleSubs] Saki - The
                # Nationals - 13' is Saki Zenkoku-hen episode 13 (Sonarr's S03), not Saki S01E13
                pool = [r for r in mine if _covers(r["title"], ep) and id(r) not in other_show
                        and _own_title_season(r["title"], series) in (None, int(ep.get("seasonNumber") or 0))
                        and not (_RE_SEASON_ONLY.search(r["title"]) and _single_as_pack(r, _season_size(sid, ep.get("seasonNumber"))))
                        and not _other_season_anime(r["title"], series, ep.get("seasonNumber"), _oa_cache)
                        and not _carries_later_anime(r["title"], series, int(str(ep.get("airDateUtc") or "0")[:4] or 0))]
            if special and pool:
                # your films, and the show's other specials that have a file: 'Afro Samurai Resurrection' is one of them
                films = audit._your_films() + [(e.get("title") or "", 1, 0) for e in specials if e.get("hasFile") and int(e.get("id") or 0) != int(ep.get("id") or 0)]
                pool = [r for r in pool if not audit._is_another_you_have(r["title"], None, title, ep.get("title") or "", films)
                        and not audit.film_for_short_special(r["title"], ep.get("title") or "", ep.get("runtime"))
                        and not _no_recap(r["title"], ep.get("title") or "") and not _season_for_special(r["title"], ep, r.get("size"))]
            cands = sorted((r for r in pool if r.get("protocol") == "usenet" or int(r.get("seeders") or 0) > 0),
                           key=lambda r: _rank(r, seadex), reverse=True)
            pushed, why, sent_title = None, "nothing found on your indexers", ""
            tries, fallback, any_ver = 0, [], []
            if len(report["sent"]) >= MAX_PUSHES:
                break
            if special and _special_in_radarr(ep, title):
                _log(key, label, now, None, "already a movie in Radarr")
                continue
            if special and _never_wanted(ep, series):
                _log(key, label, now, None, "live action or a cast show: you don't collect those")
                continue
            other = _special_in_other_series(ep, sid, title) if special else None
            if other:
                _log(key, label, now, None, f"already in your library as {other} (its own Sonarr series)")
                continue
            if special and config.ANIME_RADARR_URL:
                try:
                    routed = route_film(series, ep, dry=bool(report.get("dry")) or config.HUNT_DRY_RUN)
                except Exception:
                    routed = None
                if routed:
                    _log(key, label, now, None, "a film: " + {"added": "added to Radarr", "in_radarr": "already in Radarr"}.get(routed, "already in your library"))
                    continue
            failed = _sent_and_failed(key)
            have, poor = {}, ""
            if kind == "cutoff" and int(ep.get("episodeFileId") or 0):
                try:
                    have = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ep['episodeFileId'])}", timeout=30) or {}
                except Exception:
                    have = {}
            for r in cands:
                if r["title"] in failed:
                    continue
                if not special:
                    # the grab guard's own rules on the release's own name, before anything goes over your file
                    poor = _poor_upgrade(r, have, ep.get("runtime") or series.get("runtime")) if kind == "cutoff" else ""
                    if not poor and _foreign_only(r["title"]):
                        poor = "made for another language"
                    if not poor:
                        sev, said = audit.evaluate_grab_rules("sonarr", r["title"], title, target_year=series.get("year"), target_ids={"tvdb_id": series.get("tvdbId")},
                                                              episodes=[{"season": ep.get("seasonNumber"), "episode": ep.get("episodeNumber"), "absolute": ep.get("absoluteEpisodeNumber"),
                                                                         "title": ep.get("title"), "air_date": ep.get("airDate")}])
                        poor = said if sev == "blatant" or (sev and kind == "cutoff") else ""   # an upgrade is never worth a doubt
                    if poor:
                        why = f"left out: {poor[:120]}" if why.startswith("nothing found") else why
                        continue
                # while every refusal is only about the minimum score, look at a few more to find the best of them
                if tries >= PUSH_TRIES + (4 if fallback and len(fallback) == tries else 0):
                    break
                send = r
                if not _sonarr_maps_to(r["title"], sid, [int(ep["id"])]):
                    # Sonarr can't read this name, or reads it as another series: offer it under a clean name, but only
                    # when the release itself names exactly this one episode (a clean name never invents numbers)
                    if not ((special and id(r) in by_title) or _explicit_single(r["title"], ep)):
                        continue
                    clean = next((c for c in (_clean_title(r["title"], nm, ep["seasonNumber"], ep["episodeNumber"]) for nm in names[:2])
                                  if _sonarr_maps_to(c, sid, [int(ep["id"])])), None)
                    if not clean:
                        continue
                    send = dict(r, title=clean)
                tries += 1
                if not config.HUNT_DRY_RUN:
                    ok, rej, res = _push("sonarr", send, {"tvdbId": series.get("tvdbId")})
                else:
                    ok, rej, res = True, [], {}
                if ok:
                    sent_title = send["title"]
                    pushed = arrs.pushed_as(sent_title, r["title"])
                    why = "sent to Sonarr" + (" (dry run)" if config.HUNT_DRY_RUN else "")
                    break
                why = "Sonarr rejected: " + "; ".join(rej)[:200]
                fs = _fallback_score(rej, res)
                if fs is not None:
                    fallback.append((fs, _rank(r, seadex), send, r, res))
                if special and _only_score_or_quality(rej, res) and not _foreign_only(r["title"]):
                    any_ver.append((_rank(r, seadex), send, r))
            old_enough = str(ep.get("airDateUtc") or "9") < time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - FALLBACK_AFTER_DAYS * _DAY))
            if (any_ver and not pushed and kind == "missing" and old_enough and not config.HUNT_DRY_RUN
                    and db.get_setting("hunt_fallback", "true").lower() == "true" and not _language_gated("sonarr", series.get("qualityProfileId"))):
                # the right special, refused only for a score of 0 against your minimum of 100: any version is better than
                # none ('Princess Principal: Crown Handler Chapter 4' was refused like that on every search)
                _, send, r = max(any_ver, key=lambda x: x[0])
                try:
                    with ova.any_version(dict(series, id=sid)):
                        ok, rej, _ = _push("sonarr", send, {"tvdbId": series.get("tvdbId")})
                except Exception as ex:
                    ok, rej = False, [str(ex)[:80]]
                if ok:
                    sent_title = send["title"]
                    pushed = arrs.pushed_as(sent_title, r["title"])
                    why = "below your minimum score, taken because nothing better exists"
                else:
                    why = "Sonarr rejected: " + "; ".join(rej)[:200]
            if (not pushed and kind == "missing" and old_enough and report["fallback_left"] > 0 and not config.HUNT_DRY_RUN
                    and db.get_setting("hunt_fallback", "true").lower() == "true"
                    and not _language_gated("sonarr", series.get("qualityProfileId"))):
                # nothing went through: ask Sonarr itself, and take the best release refused only for the score.
                # When most of the season is missing, search the season so a season pack is judged as one.
                sn = ep["seasonNumber"]
                same = [e2 for k2, e2 in eps if k2 == "missing" and e2["seasonNumber"] == sn and int(e2["id"]) not in covered]
                season_mode = sn > 0 and len(same) >= 3 and len(same) >= 0.5 * max(1, _season_size(sid, sn))
                report["fallback_left"] -= 1
                try:
                    if season_mode:
                        sn_years = {int(str(e2.get("airDate") or "0")[:4] or 0) for _, e2 in eps if e2["seasonNumber"] == sn}
                        got = _next_best("sonarr", f"seriesId={sid}&seasonNumber={sn}",
                                         lambda r: r.get("fullSeason") and r.get("mappedSeasonNumber") == sn and int(r.get("mappedSeriesId") or 0) == sid
                                         and _fit_release(r.get("title") or "", series, sn, sn_years), failed)
                    else:
                        got = _next_best("sonarr", f"episodeId={ep['id']}",
                                         lambda r: int(r.get("mappedSeriesId") or 0) == sid and not r.get("fullSeason")
                                         and ep["episodeNumber"] in (r.get("mappedEpisodeNumbers") or []) and r.get("mappedSeasonNumber") == sn
                                         and _fit_release(r.get("title") or "", series, sn, {int(str(ep.get("airDate") or "0")[:4] or 0)})
                                         and (sn > 0 or _special_release_ok(r.get("title") or "", ep, specials, title)), failed)
                except Exception as ex:
                    got, why = None, why + f" | next-best search failed: {str(ex)[:80]}"
                if got:
                    sent_title, pushed = got[0], got[0]
                    why = (f"next best: nothing reaches your minimum score; this {'season pack' if season_mode else 'release'} "
                           f"scores {got[1]}. Sonarr upgrades it when a better one appears")
                    if season_mode:
                        for e2 in same:
                            if e2["id"] != ep["id"]:
                                covered.add(int(e2["id"]))
                                _log(f"sonarr:ep:{e2['id']}", label, now, pushed, "covered by the next-best season pack sent for " + label)
            if (special and not pushed and kind == "missing" and (cands or by_title) and report["fallback_left"] > 0
                    and not config.HUNT_DRY_RUN and db.get_setting("hunt_fallback", "true").lower() == "true"
                    and not _language_gated("sonarr", series.get("qualityProfileId"))):
                # a special named by its own title that Sonarr can't number: Sonarr's own search for the episode
                # finds it too, and it is grabbed onto this episode (what was done by hand for the specials gap)
                report["fallback_left"] -= 1
                try:
                    got = _special_override(sid, ep, specials, title, {r["title"] for r in pool}, series.get("qualityProfileId"), failed)
                except Exception as ex:
                    got, why = None, why + f" | special override failed: {str(ex)[:80]}"
                if got:
                    sent_title, pushed = got, got
                    why = "a special Sonarr couldn't number, found by its own title and grabbed onto this episode"
            if special and not pushed and not cands and int(ep["id"]) in left_out:
                why = "deferred: the show's other specials were searched first"
            if cands and not tries and not pushed:
                why = f"{len(cands)} release(s) found, but Sonarr maps none of them to this episode"
            if config.HUNT_DRY_RUN and not pushed:
                report.setdefault("audit", []).append({
                    "item": label, "why": why, "queries": names, "results": len(results), "named_show": len(mine),
                    "covering": len(cands), "sample_named": [r["title"] for r in mine[:6]],
                    "sample_unnamed": [r.get("title") for r in results if r not in mine][:4],
                    "abs": ep.get("absoluteEpisodeNumber"), "season": ep.get("seasonNumber"), "episode": ep.get("episodeNumber"),
                    "ep_title": ep.get("title")})
            _log(key, label, now, pushed, why, miss=not why.startswith("deferred:"))
            (report["sent"] if pushed else report["missed"]).append(f"{label}: {pushed or why}")
            if pushed:
                # a season pack may cover the other wanted episodes too: don't push them again this run
                for _, e2 in eps:
                    if e2["id"] != ep["id"] and int(e2["id"]) not in covered and _covers(sent_title, e2):
                        covered.add(int(e2["id"]))
                        _log(f"sonarr:ep:{e2['id']}", label, now, pushed, "covered by a pack sent for " + label)
    return budget


# ------------------------------------------------------------------------------------------------ any version
FILL_SEASONS_PER_RUN = 40     # Sonarr season searches per run for seasons nothing in your profile can fill
FILL_MAX_GB_PER_RUN = 250     # downloads this pass may start per run (the downloads drive is shared)
FILL_SIZE_FLOOR = 0.4         # a release this share of Sonarr's minimum size still counts (old SD shows run small)
_RE_SIZE_MIN = _re.compile(r"([\d.]+)\s*(KB|MB|GB|TB) is smaller than minimum allowed ([\d.]+)\s*(KB|MB|GB|TB)", _re.I)
_RE_UNMAPPED = _re.compile(r"unable to identify correct episode", _re.I)
_RE_NOT_SERIES = _re.compile(r"\b(?:movie|movies|film|ova|oad|special|specials|recap|vol(?:ume)?\.?\s*\d|part\s*\d|disc\s*\d|soundtrack|ost|"
                             r"s0*[2-9]\b|s\d{2,}|season\s*[2-9])", _re.I)
_UNIT = {"KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


_PROFILE_SCORES = {}


def _penalised_formats(r, profile_id):
    """Names of the custom formats your profile scores below zero that this release carries."""
    pid = int(profile_id or 0)
    if pid not in _PROFILE_SCORES:
        try:
            p = http_pool.arr_req("sonarr", "GET", f"/api/v3/qualityprofile/{pid}", timeout=30) or {}
            _PROFILE_SCORES[pid] = {str(f.get("name") or ""): int(f.get("score") or 0) for f in p.get("formatItems") or []}
        except Exception:
            _PROFILE_SCORES[pid] = {}
    sc = _PROFILE_SCORES[pid]
    return {str(f.get("name") or "") for f in r.get("customFormats") or [] if sc.get(str(f.get("name") or ""), 0) < 0}


_LAST_RESORT_PENALTIES = {"av1", "anime lq groups", "obfuscated", "bad dual groups"}   # rather a poor copy than no copy at all (old shows): your call


def _penalised_for_its_name(r, name):
    """A format for a list of groups that hits a word of the show's own title: a French group is called 'Galactic', so
    every 'Legend of the Galactic Heroes' had -10000 points as a French release. -> bool"""
    t = _re.sub(r"[._]", " ", r.get("title") or "")
    try:
        forms = config.ttl_cached("sonarr_customformats", 3600, lambda: http_pool.arr_req("sonarr", "GET", "/api/v3/customformat", timeout=60) or [])
        specs = next(f.get("specifications") or [] for f in forms if f.get("name") == name)
    except Exception:
        return False
    hits = {str(s.get("name") or "").lower() for s in specs if len(str(s.get("name") or "")) >= 2 and _re.search(rf"(?<!\w){_re.escape(str(s['name']))}(?!\w)", t, _re.I)}
    show = " " + _show_name(r.get("title") or "") + " "
    return bool(hits) and all(f" {parser.norm_title(h)} " in show for h in hits) and _release_group_of(r.get("title")) not in hits


def _last_resort_ok(r, profile_id, pack=False):
    """Refused only for penalties you accept when nothing else exists (AV1), plus the usual score/size reasons."""
    pen = _penalised_formats(r, profile_id)
    if not pen or not {x.lower() for x in pen if not _penalised_for_its_name(r, x)} <= _LAST_RESORT_PENALTIES:
        return False
    if int(r.get("size") or 0) < 50e6:
        return False
    rej = _reasons(r, pack)
    for x in rej:
        if _RE_CF_MIN.search(x or "") or _RE_SIZE_MIN.search(x or ""):
            continue
        return False
    return True


# refusals that say nothing about the release itself, when the episode has no copy at all
_RE_NO_MATTER = _re.compile(r"runtime of all episodes is 0|is not wanted in profile|^not enough seeders: [1-9]", _re.I)
# ... and those of a pack that also holds episodes you have: only its missing ones are imported
_RE_HAVE_SOME = _re.compile(r"^existing file on disk|season pack does not meet the upgrade criteria|^episode wasn't requested", _re.I)


def _reasons(r, pack=False):
    """The refusals that count. A size without a known episode length counts only below 50 MB a file. -> [reason]"""
    rej = [str(x.get("reason") if isinstance(x, dict) else x) for x in r.get("rejections") or []]
    unknown_len = any("runtime of all episodes is 0" in x.lower() for x in rej)
    out = []
    for x in rej:
        if _RE_NO_MATTER.search(x) or (pack and _RE_HAVE_SOME.search(x)):
            continue
        if unknown_len and _RE_SIZE_MIN.search(x):
            continue
        out.append(x)
    return out


def _any_version_ok(r, pack=False):
    """Sonarr refused this release only because it isn't what your profile prefers: the minimum custom-format score
    (with a score that isn't negative: no AV1, raws or other formats you penalise) and/or a size somewhat under
    Sonarr's minimum (40%+; a 1981 TV show in 480p is small). Anything else - wrong series, blocklisted, unwanted
    quality, language - still keeps it out. -> bool"""
    if int(r.get("customFormatScore") or 0) < 0 or int(r.get("size") or 0) < 50e6:
        return False
    rej = _reasons(r, pack)
    if not rej:
        return True
    for x in rej:
        m = _RE_CF_MIN.search(x or "")
        if m:
            if int(m.group(1)) < 0 or int(r.get("customFormatScore") or 0) < 0:
                return False
            continue
        m = _RE_SIZE_MIN.search(x or "")
        if m and float(m.group(1)) * _UNIT[m.group(2).upper()] >= FILL_SIZE_FLOOR * float(m.group(3)) * _UNIT[m.group(4).upper()]:
            continue
        return False
    return True


_RE_BUNDLE = _re.compile(r"\+.*\+|\(\s*s\d+\s*\+|\b(?:movies?|films?)\b.*\b(?:ova|s\d)|\b(?:ova|s\d+)\b.*\b(?:movies?|films?)\b", _re.I)


def _bundle(title):
    """Several shows, seasons or films in one download ('Strike Witches (S1 +S2 + 501st + Movie), Brave Witches')."""
    return bool(_RE_BUNDLE.search(title) or _RE_MULTI_SEASON.search(title))


_RE_YEAR_TAG = _re.compile(r"[(\[]\s*((?:19[5-9]|20[0-3])\d)\s*[)\]]")


def _other_year(title, year):
    """The release names a year in brackets and it isn't this show's: 'Loner Life in Another World (2024)' is not
    Another World (2019), however well the words match."""
    ys = [int(y) for y in _RE_YEAR_TAG.findall(title or "")]
    return bool(ys and year and all(abs(y - int(year)) > 1 for y in ys))


_RE_DISC = _re.compile(r"\b(?:BDMV|ISO|full[\s._-]*disc|untouched|COMPLETE[\s._-]*BLU-?RAY|BD(?:25|50|66|100))\b|\bBlu-?ray\W+(?:AVC|HEVC|VC-?1|MPEG-?2)\b(?!.*\b(?:Opus|AAC|DDP|E-?AC-?3))", _re.I)
MAX_GB_PER_MIN = 0.4          # a 1080p remux runs ~0.25-0.35 GB a minute


def _too_small_for(r, ser, season_size):
    """A 'season pack' that can't hold the season: 4.9 GB in 720p for 75 episodes is 65 MB each (it held 12). Under 60 MB for 24
    minutes, 75 MB when it says 720p or more; not for HEVC and AV1, which may be that small. -> bool"""
    t = r.get("title") or ""
    if season_size < 6 or _re.search(r"\b(?:hevc|[xh][. ]?265|av1|mini)\b", t, _re.I):
        return False
    each = int(r.get("size") or 0) / season_size / ((int(ser.get("runtime") or 0) or 24) / 24)
    return each < (75e6 if _re.search(r"\b(?:720|1080|2160)p", t, _re.I) else 60e6)


def _too_heavy(r, ser, season_size, whole=False):
    """A disc image, or far more data per minute than even a remux: 'Strike.Witches.501st...Take.Off.S01.1080p.JPN.
    Blu-ray.AVC.LPCM' was 108 GB for twelve 4-minute episodes. Sonarr can't import disc folders either."""
    if _RE_DISC.search(r.get("title") or ""):
        return True
    n = season_size if whole else (len(r.get("mappedEpisodeNumbers") or []) or (season_size if r.get("fullSeason") else 1))
    rt = int(ser.get("runtime") or 0) or 24
    return int(r.get("size") or 0) / 1e9 > MAX_GB_PER_MIN * rt * max(1, n)


_RE_UNKNOWN_SERIES = _re.compile(r"^unknown series", _re.I)
# made for viewers of another language, with no English: '[Leg: Shin Seiki Animes]' (Portuguese subtitles),
# 'Goldorak.S01E70.MULTi.1080p.WEBRip' (French scene: MULTi = French + Japanese audio, French subtitles only)
_RE_FOREIGN_ONLY = _re.compile(r"\b(?:leg|legendad[oa]s?|legendas|dublad[oa]|vostfr|vosta|vosi|sub[\s._-]?(?:esp|ita|french|fra?|ptbr|pt)|"
                               r"castellano|latino|pt[\s._-]?br|vff|vfq|vfi|vf2|truefrench|multi(?![\s._-]?(?:audio|subs?|lang)))\b|"
                               r"\b(?:french|german)(?=[\s._-]*(?:\d{3,4}p|web|blu-?ray|bd|dvd|hdtv|dl\b|subs?\b|dub|[xh]\.?26|aac|ac3|e?ac-?3|flac|[\])]|$))|"
                               r"\bsub\b.*-fw$|"   # group FW: French web releases, 'SUB' = French subtitles
                               # Chinese web groups and iQIYI: Chinese subtitles only (all five of CHDWEB's Great Teacher Onizuka OVAs;
                               # 50 GB of 'Mermaid.Melody.S01.2160p.IQ.WEB-DL-HDSWEB' taken over an English-subtitled DVD pack)
                               r"-(?:hdsweb|chdweb|hhweb|adweb|mweb|ourtv)\b|\b(?:iq|iqiyi|youku)[\s._-]+web", _re.I)
_RE_ENGLISH = _re.compile(r"\b(?:eng(?:lish)?|en|dual[\s._-]?audio|multi[\s._-]?subs?|multisub)\b", _re.I)


# groups whose MULTi has English in it (all of these are in the library with English subtitles)
_RE_MULTI_ENGLISH = _re.compile(r"\bmulti\b.*(?:demihuman|nandesuka|toonshub|sylvar|varyg|smurf|flugel)", _re.I)


# dubs nobody licensed: a fan or AI dub, English voices over the picture and no subtitles. The Mermaid Melody sets say so nowhere
# (ADV's real dub never came out); your call: not wanted
_RE_FAKE_DUB = _re.compile(r"\bfan[\s._-]?dub(?:bed)?\b|\bAI[\s._-]?dub(?:bed)?\b|^mermaid[\s._]melody\b.*\b1080p[\s._]web-?dl[\s._]aac[\s._]?2\.0[\s._]x264\b", _re.I)


def learn_language(group, good):
    """What the subtitle check found in a download: a group whose files keep coming without English isn't taken again ('...NF.WEB-DL.
    DUAL-sh4down' is Portuguese + Japanese and went over two English-dubbed Hunter x Hunter files)."""
    g = str(group or "").strip().lower()
    if len(g) < 3:
        return
    d = json.loads(db.get_setting("group_languages", "{}") or "{}")
    row = d.setdefault(g, [0, 0])
    row[0 if good else 1] += 1
    db.set_setting("group_languages", json.dumps(d))


def _foreign_groups():
    try:
        d = config.ttl_cached("group_languages", 300, lambda: json.loads(db.get_setting("group_languages", "{}") or "{}"))
    except Exception:
        d = {}
    return {"sh4down"} | {g for g, (good, bad) in (d.items() if isinstance(d, dict) else ()) if bad >= 2 and not good}


def _of_group(t, groups):
    """'...-sh4down' or '[Group] ...' -> bool"""
    m = {x.lower() for x in _re.findall(r"-([A-Za-z0-9]+)(?:\.\w{2,4})?\s*$|^\[([^\]]+)\]", t or "") for x in x if x}
    return bool(m & {g.lower() for g in groups if g})


def _poor_upgrade(r, have, minutes):
    """An upgrade must be worth it. Not the release you already have under another name (26 Bubblegum Crisis episodes were fetched
    again, byte for byte the same), and not a file far too big for one episode. have: Sonarr's record of your file. -> reason or ''"""
    t = r.get("title") or ""
    if int(r.get("size") or 0) / 1e9 > MAX_GB_PER_MIN * max(1, int(minutes or 24)):
        return "far too big for one episode"
    g = str((have or {}).get("releaseGroup") or "").strip()
    q = (((have or {}).get("quality") or {}).get("quality") or {}).get("resolution")
    res = _re.search(r"(\d{3,4})p", t)
    if len(g) >= 3 and _re.search(r"(?<![A-Za-z0-9])" + _re.escape(g) + r"(?![A-Za-z0-9])", t, _re.I) and (not res or not q or int(res.group(1)) <= int(q)):
        return f"the release you already have ({g})"
    langs = str(((have or {}).get("mediaInfo") or {}).get("audioLanguages") or "").lower()
    if "eng" in langs and not says_dubbed(t) and not _re.search(r"\b(?:dual|multi)\b|\beng?\s*\+|\+\s*eng?\b", _re.sub(r"[._-]", " ", t), _re.I):
        return "your file has English audio, this release doesn't say so"
    return ""


def _foreign_only(t):
    """'Really Is Sakamoto a Pervert? Sera's French Revolution' is an episode title: the word counts only next to the
    technical tags. What slips through is caught after import (subcheck: no English subtitles). -> bool"""
    if _RE_FAKE_DUB.search(t or "") or _of_group(t, _foreign_groups()):
        return True
    m = _RE_FOREIGN_ONLY.search(t or "")
    if not m or _RE_ENGLISH.search(t or ""):
        return False
    return not (m.group(0).lower() == "multi" and _RE_MULTI_ENGLISH.search(t))


_RE_YEAR = _re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")


def _whole_season_pack(r, sid, sn, size_sn, regular, ser, tgt, season_years=()):
    """A pack whose only fault is that Sonarr can't number it, or can't tie it to a show, and that names exactly
    this show and this one season: 'Getter Robo S01 (1973) 1 - 51' for Getter Robo season 1 (51 episodes, 1974).
    A season tag must match; a pack with none counts only for a one-season show. A year must be the show's (±1),
    and an episode range must be this season, start to end. -> bool"""
    t = r.get("title") or ""
    rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in r.get("rejections") or []]
    mapped = int(r.get("mappedSeriesId") or 0)
    if not rej or _bundle(t) or _RE_MULTI_SEASON.search(t) or _foreign_only(t) or (size_sn > 1 and _one_file(t)):
        return False
    if mapped == sid:
        if not all(_RE_UNMAPPED.search(x) for x in rej):
            return False
    elif mapped or not all(_RE_UNKNOWN_SERIES.search(x) or _RE_UNMAPPED.search(x) for x in rej):
        return False
    tags = {int(m.group(1)) for m in _RE_SEASON_ONLY.finditer(t)}
    if tags and tags != {sn}:
        return False
    if _RE_NOT_SERIES.search(_RE_SEASON_ONLY.sub(" ", t)):
        return False
    rng = _episode_range(t)
    if rng and not (rng[0] <= 1 and size_sn <= rng[1] <= size_sn + 2):
        return False
    if not tags and regular != {sn} and (not rng or sn != min(regular)):
        return False   # no season named: only the first season of a longer show, and only with its whole range
    yr = int(ser.get("year") or 0)
    if yr and any(abs(int(y) - yr) > 1 for y in _RE_YEAR.findall(t)):
        return False
    if int(r.get("size") or 0) < 80e6 * size_sn:
        return False
    return (_names_exactly(t, tgt) and (audit.release_title_score(t, tgt) or 0) >= 0.8
            and not _named_for_another(t, ser, season_years))


def _unknown_single(r, sn, all_eps, ser, tgt):
    """The one episode an unrecognised single-episode release is: Sonarr said 'Unknown Series', the name is exactly
    this show, and it carries one number (the episode in a one-season show or under a matching season tag, else
    the absolute number). -> Sonarr episode dict or None"""
    t = r.get("title") or ""
    rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in r.get("rejections") or []]
    if int(r.get("mappedSeriesId") or 0) or not rej or not all(_RE_UNKNOWN_SERIES.search(x) for x in rej):
        return None
    if _bundle(t) or _foreign_only(t) or _episode_range(t) or _RE_MULTI_SEASON.search(t) or _RE_NOT_SERIES.search(_RE_SEASON_ONLY.sub(" ", t)):
        return None
    p = parser.parse_anime_filename(t)
    n = p.get("episode")
    if not n or (p.get("ep_end") and p["ep_end"] != n) or int(r.get("size") or 0) < 40e6:
        return None
    yr = int(ser.get("year") or 0)
    if yr and any(abs(int(y) - yr) > 1 for y in _RE_YEAR.findall(t)):
        return None
    if not _names_exactly(t, tgt) or _named_for_another(t, ser, {int(str(e.get("airDate") or "0")[:4] or 0)
                                                                  for e in all_eps if e.get("seasonNumber") == sn}):
        return None
    tags = {int(m.group(1)) for m in _RE_SEASON_ONLY.finditer(t)} | ({int(p["season"])} if p.get("season") is not None else set())
    regular = {int(e.get("seasonNumber") or 0) for e in all_eps if int(e.get("seasonNumber") or 0) > 0}
    if tags and tags != {sn}:
        return None
    if tags or regular == {sn}:
        hit = [e for e in all_eps if e.get("seasonNumber") == sn and e.get("episodeNumber") == n]
    else:
        hit = [e for e in all_eps if e.get("absoluteEpisodeNumber") == n and e.get("seasonNumber") == sn]
    return hit[0] if len(hit) == 1 else None


def _show_name(rel_title):
    """The release's show name, normalised, without episode range, season tag or 'complete/batch' words."""
    rng = _episode_range(rel_title)
    if rng:   # 'Getter Robo (1973) 1 - 51' parses as 'Getter Robo 1'
        rel_title = _re.sub(r"(?<![\d.])0*%d\s*(?:-|~|to)\s*0*%d(?!\d)" % rng, " ", rel_title, count=1)
    t = parser.parse_anime_filename(rel_title).get("title") or ""
    head = _RE_SEASON_ONLY.split(t, maxsplit=1)[0]   # the name ends at a season tag: 'Saint Seiya Omega S02 MULTi'
    t = head if head.strip() else _RE_SEASON_ONLY.sub(" ", t)
    return parser.norm_title(_re.sub(r"\b(?:the\s+)?(?:complete|batch|series|collection|tv|bd|dvd|box)\b", " ", t, flags=_re.I))


def _names_exactly(rel_title, tgt):
    """No numbers to check a pack against, so its show name must be this show and nothing more: 'Hello World and
    Another World' is not 'Another World (2019)'."""
    want = {parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in [tgt.get("title")] + list(tgt.get("alt_titles") or [])} - {""}
    # the other language's title often stands in brackets: '[trisk] Kodomo no Omocha (Kodocha) (1996) (BD 480p HEVC Opus)'
    has = {_show_name(rel_title), _show_name(_re.sub(r"\([^)]*\)", " ", rel_title or ""))}
    return bool(has & want or {_short_vowels(x) for x in has if len(x) >= 8} & {_short_vowels(x) for x in want if len(x) >= 8})


def _bracket_names_another(rel_title, ser, season_years=()):
    """The full name in brackets is another anime's own main title: 'Saint Seiya - S03E01 - 1080p CR WEB-DL ... (Saint
    Seiya: Knights of the Zodiac, Dual-Audio, Multi-Subs)' is the 2019-2024 remake, not the 1986 show. -> bool"""
    years = {int(ser.get("year") or 0)} | {int(y) for y in season_years if y}
    years.discard(0)
    mine = {parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or []]}
    if not years:
        return False
    try:
        from . import animedb
        for inner in _re.findall(r"\(([^()]{8,})\)", rel_title or ""):
            nt = parser.norm_title(inner.split(",")[0])
            if len(nt.split()) < 2 or nt in mine:
                continue
            own = [int(h["year"]) for h in animedb.lookup_title(nt, limit=12) if h.get("year") and parser.norm_title(h.get("title") or "") == nt]
            if own and not any(abs(a - y) <= 1 for a in own for y in years):
                return True
    except Exception:
        pass
    return False


def _named_for_another(rel_title, ser, season_years=()):
    """The release's show name is the main title of another anime from another year, and of none from this show's:
    'SAINT SEIYA - Knights of the Zodiac S02' is the 2019 Netflix series, though the 1986 Saint Seiya was also sold
    as 'Knights of the Zodiac'. An alias alone can't tie a release to this show. -> bool"""
    if _bracket_names_another(rel_title, ser, season_years):
        return True
    try:
        from . import animedb
        nt = _show_name(rel_title)
        if not nt or nt == parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", ser.get("title") or "")):
            return False
        # any exact name of an entry counts, not only its main title: 'Mazinger Edition Z: The Impact!' is an English
        # name of 'Shin Mazinger Shougeki! Z-hen' (2009), whose BD remux was grabbed as Mazinger Z (1972) S01E01-26
        hits = [h for h in animedb.lookup_title(nt, limit=12) if h.get("year")]
    except Exception:
        return False
    years = {int(ser.get("year") or 0)} | {int(y) for y in season_years if y}
    years.discard(0)
    if not years or not hits:
        return False
    # a TVDB season can be a later anime under its own name ('Saint Seiya' S04 = The Hades Chapter, 2002)
    return not any(abs(int(h["year"]) - y) <= 1 for h in hits for y in years)


def _carries_later_anime(rel_title, ser, ep_year, lookup=None):
    """The name carries the longer title of an anime made two or more years after this episode: 'SubsPlease-Sousei no
    Aquarion-Myth of Emotions-11' (2025) was sent as an upgrade of Aquarion (2005) S01E11. -> bool"""
    if not ep_year:
        return False
    if lookup is None:
        from . import animedb
        lookup = animedb.longer_titles
    text = f" {parser.norm_title(_re.sub(r'[._-]', ' ', rel_title or ''))} "
    for base in {_re.sub(r"\s*\(\d{4}\)\s*$", "", t or "") for t in [(ser or {}).get("title")] + [a.get("title") for a in (ser or {}).get("alternateTitles") or []]} - {""}:
        bn = parser.norm_title(base)
        if len(bn) < 4 or f" {bn} " not in text:
            continue
        for h in config.ttl_cached(f"longer:{bn}", 3600, lambda: lookup(base)):
            for t in [h.get("title")] + list(h.get("synonyms") or []):
                n = parser.norm_title(t or "")
                rest = n[n.find(bn) + len(bn):].split() if bn in n else []
                # 'Aquarion Evol': one word of 4+ letters or two words more than the show's own name
                if int(h.get("year") or 0) >= int(ep_year) + 2 and rest and (len(rest) >= 2 or len(rest[0]) >= 4) and f" {bn} {' '.join(rest)} " in text:
                    return True
    return False


def _other_anime(rel_title, ser, season=None):
    """The release's show name is another anime in the offline database: '[F-R] Souten no Ken Re-Genesis / Fist of the
    Blue Sky Re-Genesis S01' is AniDB 13540 (2018), not Fist of the Blue Sky (2006, AniDB 4750), though Sonarr mapped
    it there. Unknown names say nothing. A group that numbers this show's seasons its own way counts as
    wrong too. -> bool"""
    if season is not None and _misnumbered(rel_title, ser, season):
        return True
    if season is not None and int(season) > 0 and _own_title_season(rel_title, ser) not in (None, int(season)):
        return True   # 'Kinnikuman Scramble for The Throne 04' is season 2's, though Sonarr reads S01E04
    try:
        from . import animedb
    except Exception:
        return False
    def ids(name):
        return {int(x["anidb_id"]) for x in animedb.lookup_title(name) if x.get("anidb_id")}
    t = _re.sub(r"^\s*\[[^\]]*\]\s*", "", parser.bracket_group(rel_title))
    t = _re.split(r"\s+(?:S\d{1,2}\b|\(|\[|-\s*\d)", t)[0]
    rel_ids = set()
    for seg in t.split(" / "):
        rel_ids |= ids(seg.strip())
    if not rel_ids:
        return False
    mine = set()
    if season is not None and ser.get("tvdbId"):
        # the AniDB entries this TVDB season is: Fist of the Blue Sky S01 is the 2006 show (4750), S02 is Re:Genesis
        # (13540), so a 'Re-Genesis S01' pack Sonarr maps to S01 is the wrong season, though the same Sonarr series
        try:
            mappings.MAPPINGS.refresh_if_needed()
            for ep in (1, 2):
                mine |= {int(h[0]) for h in mappings.MAPPINGS.resolve_episode(tvdb_id=ser["tvdbId"], season=int(season), episode=ep,
                                                                              media_type="show") or []}
        except Exception:
            pass
    if not mine and season is not None and ser.get("tvdbId"):
        # this season isn't in the mapping lists, but another season is that anime: the release is that season
        for other in sorted({int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []} - {0, int(season)}):
            try:
                theirs = {int(h[0]) for h in mappings.MAPPINGS.resolve_episode(tvdb_id=ser["tvdbId"], season=other, episode=1,
                                                                                media_type="show") or []}
            except Exception:
                theirs = set()
            if theirs and rel_ids <= theirs:
                return True
    if not mine:
        for n in [ser.get("title") or ""] + [a.get("title") or "" for a in ser.get("alternateTitles") or []]:
            mine |= ids(_re.sub(r"\s*\(\d{4}\)\s*$", "", n))
    return bool(mine) and not (rel_ids & mine)


def _pack_score_ok(title, ser):
    """An unnumbered pack's profile score isn't negative, or its only penalty is one you accept as a last resort (AV1)."""
    try:
        p = http_pool.arr_req("sonarr", "GET", f"/api/v3/parse?title={urllib.parse.quote(title)}", timeout=30) or {}
    except Exception:
        return False
    if int(p.get("customFormatScore") or 0) >= 0:
        return True
    pen = {x.lower() for x in _penalised_formats(p, ser.get("qualityProfileId"))}
    return bool(pen) and pen <= _LAST_RESORT_PENALTIES


def _alive(r):
    if _RE_UPSCALE.search(r.get("title") or ""):
        return False
    return r.get("protocol") == "usenet" or int(r.get("seeders") or 0) > 0


def _any_rank(r):
    return (int(r.get("customFormatScore") or 0), int(r.get("qualityWeight") or 0), int(r.get("seeders") or 0), int(r.get("size") or 0))


FILL_RULES = "11.3.10"


def _one_file(t):
    """The name of one video file, not of a pack: it ends in .mkv, or carries a checksum and no range ('Hajimari no
    Boukensha-tachi Legend of Crystania[712x472][EB9BA832].mkv' is the film, not the three OVAs). -> bool"""
    return bool(_re.search(r"\.(?:mkv|mp4|avi|ogm)\W*$", t or "", _re.I) or (_RE_CRC.search(t or "") and not _episode_range(t or "")))


def _own_season_numbers(t, ser):
    """The release's group is known to cut this show into seasons of its own, in any season: its 'S01' pack is 15 of
    Saint Seiya's 73 episodes. -> bool"""
    return any(_misnumbered(t, ser, s) for s in {int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []} | {1, 2, 3, 4, 5} if s > 0)


def _part_packs(res, sn, still, ser, tgt, sn_years, clean, max_gb, guard_ok, first=1):
    """Packs of a stretch of the season: '[Project MUSCLE] Kinnikuman Episodes 7-12 (DVD 480p)'. Only when the name is
    this show's and Sonarr maps it to this season or can't read it; the most open episodes first.
    -> [(release, [episode ids])]"""
    out, left = [], dict(still)
    cands = []
    for r in res:
        t = r.get("title") or ""
        rng = _episode_range(t)
        if not rng or rng[1] - rng[0] < 1 or int(r.get("mappedSeriesId") or 0) not in (0, int(ser.get("id") or 0)):
            continue
        if int(r.get("mappedSeriesId") or 0) and r.get("mappedSeasonNumber") not in (None, sn):
            continue
        tags = {int(m.group(1)) for m in _RE_SEASON_ONLY.finditer(t)}
        if tags != {sn} and (tags or sn != first):
            continue   # a bare range counts from the first season: 'Getter Robo (1973) 1 - 51' isn't Getter Robo G or Arc
        if _RE_DISC.search(t) or _bundle(t) or _foreign_only(t) or _other_year(t, ser.get("year")) or _other_anime(t, ser, sn) or _named_for_another(t, ser, sn_years):
            continue
        if not _names_exactly(_re.sub(r"\b(?:episodes?|eps?)\b", " ", t, flags=_re.I), tgt):
            continue
        if id(r) not in clean and not _any_version_ok(r, pack=True) and not _last_resort_ok(r, ser.get("qualityProfileId"), pack=True) \
                and not all(_RE_UNKNOWN_SERIES.search(x) or _RE_UNMAPPED.search(x) for x in _reasons(r, pack=True)):
            continue
        cands.append((r, rng))
    while left and cands:
        cover = lambda c: {n for n in left if c[1][0] <= n <= c[1][1]}
        r, rng = max(cands, key=lambda c: (len(cover(c)), id(c[0]) in clean, int(c[0].get("qualityWeight") or 0), int(c[0].get("seeders") or 0)))
        nums = cover((r, rng))
        if not nums:
            break
        cands.remove((r, rng))
        gb = int(r.get("size") or 0) / 1e9
        if gb > max_gb or gb > 2 + 2 * len(nums) or not guard_ok(r, nums):
            continue
        max_gb -= gb
        out.append((r, [int(left[n]["id"]) for n in nums]))
        left = {n: e for n, e in left.items() if n not in nums}
    return out


def _numbers_of(picks, missing):
    """Which missing episodes these releases hold. missing: {number: episode}. -> set of numbers"""
    out = set()
    for r, ep_ids in picks:
        if ep_ids:
            out |= {n for n, e in missing.items() if int(e["id"]) in ep_ids}
        elif r.get("fullSeason"):
            out |= set(missing)
        else:
            out |= {int(n) for n in r.get("mappedEpisodeNumbers") or []} & set(missing)
    return out


def _first_run(all_eps, n):
    """The show's first n regular episodes, when their absolute numbers are 1-n. Later series can count from 1 again
    (Saint Seiya's season 10 has 75-98 too, and a pack of 001-114 was linked to it). -> [episode] or None"""
    run = sorted((e for e in all_eps if int(e.get("seasonNumber") or 0) > 0), key=lambda e: (int(e["seasonNumber"]), int(e["episodeNumber"])))[:n]
    return run if len(run) == n and [int(e.get("absoluteEpisodeNumber") or 0) for e in run] == list(range(1, n + 1)) else None


def _would_replace(r, eps, files, order):
    """The files Sonarr would put this pack's own over: it takes every file of a pack that isn't worse than yours, whatever
    the pack was fetched for (a 1080p upscale went over 50 good Pokemon files for two missing ones).
    files: episode file id -> (quality id, format score). order: the profile's quality ids, worst first. -> count"""
    q = int((((r.get("quality") or {}).get("quality") or {}).get("id")) or 0)
    if q not in order:
        return 0
    n = 0
    for fid in {int(e.get("episodeFileId") or 0) for e in eps if e.get("hasFile")}:
        have, score = files.get(fid, (None, 0))
        if have in order and (order.index(q) > order.index(have) or (order.index(q) == order.index(have) and int(r.get("customFormatScore") or 0) >= score)):
            n += 1
    return n


def _replaces(sid, ser, all_eps):
    """-> a check for one show: (release, the episodes it holds) -> how many of its files the pack would replace"""
    if not any(e.get("hasFile") for e in all_eps):
        return lambda r, eps: 0
    try:
        files = {int(f["id"]): (int(f["quality"]["quality"]["id"]), int(f.get("customFormatScore") or 0))
                 for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(sid)}", timeout=60) or []}
        prof = http_pool.arr_req("sonarr", "GET", f"/api/v3/qualityprofile/{int(ser.get('qualityProfileId'))}", timeout=30) or {}
        order = [int(q["id"]) for it in prof.get("items") or [] for q in ([it["quality"]] if it.get("quality") else [x["quality"] for x in it.get("items") or []])]
    except Exception as ex:
        print(f"[WARN] Could not read the files of {ser.get('title')}: {str(ex)[:100]}")
        return lambda r, eps: 1      # unknown: better no pack than one over your files
    return lambda r, eps: _would_replace(r, eps, files, order)


def _gap_pack(res, sid, sn, still, all_eps, ser, tgt, sn_years, rank, clean, max_gb, guard_ok):
    """One pack for the episodes still open, though it holds others you already have. Either this season's pack, or the
    whole show by absolute numbers ('Saint Seiya (1986) 001-114'). -> (release, [episode ids]) or None"""
    regular = {int(e.get("seasonNumber") or 0) for e in all_eps if int(e.get("seasonNumber") or 0) > 0}
    size_sn = max(1, sum(1 for e in all_eps if int(e.get("seasonNumber") or 0) == sn))
    season_ids = [int(e["id"]) for e in all_eps if int(e.get("seasonNumber") or 0) == sn]
    out = []
    for r in res:
        t = r.get("title") or ""
        if int(r.get("size") or 0) / 1e9 > max_gb or _RE_DISC.search(t) or _bundle(t) or _foreign_only(t) or (size_sn > 1 and _one_file(t)):
            continue
        if _other_year(t, ser.get("year")) or _other_anime(t, ser, sn) or _named_for_another(t, ser, sn_years):
            continue
        mapped, rng = int(r.get("mappedSeriesId") or 0), _episode_range(t)
        ids = None
        if rng and mapped in (0, sid) and _names_exactly(t, tgt) and rng[0] <= 1:
            # numbered through the whole show: every open episode's absolute number has to be in the range
            holds = {}
            for e in _first_run(all_eps, rng[1]) or sorted(all_eps, key=lambda e: int(e.get("seasonNumber") or 0)):
                if int(e.get("seasonNumber") or 0) > 0 and rng[0] <= int(e.get("absoluteEpisodeNumber") or 0) <= rng[1]:
                    holds.setdefault(int(e["absoluteEpisodeNumber"]), e)   # one episode per number, the earliest season's
            holds = list(holds.values())
            top = max([int(e.get("absoluteEpisodeNumber") or 0) for e in all_eps if int(e.get("seasonNumber") or 0) == sn] or [0])
            if rng[1] >= top > 0 and {int(e["id"]) for e in still.values()} <= {int(e["id"]) for e in holds}:
                ids = [int(e["id"]) for e in holds if not e.get("hasFile") and e.get("monitored")]
        if not ids and _own_season_numbers(t, ser):
            continue
        if not ids and mapped == sid and r.get("fullSeason") and r.get("mappedSeasonNumber") == sn and not _RE_NOT_SERIES.search(_RE_SEASON_ONLY.sub(" ", t)):
            ids = season_ids
        if not ids and _whole_season_pack(r, sid, sn, size_sn, regular, ser, tgt, sn_years):
            ids = season_ids
        if not ids or not guard_ok(r, set(still)):
            continue
        if id(r) not in clean:
            unread = all(_RE_UNKNOWN_SERIES.search(x) or _RE_UNMAPPED.search(x) for x in _reasons(r, pack=True))
            if not (unread and _pack_score_ok(t, ser)) and not _any_version_ok(r, pack=True) and not _last_resort_ok(r, ser.get("qualityProfileId"), pack=True):
                continue
        out.append((r, ids))
    if out:
        over = _replaces(sid, ser, all_eps)
        whole = [e for e in all_eps if int(e.get("seasonNumber") or 0) > 0]
        kept = [p for p in out if not over(p[0], [e for e in whole if int(e.get("seasonNumber") or 0) == sn] if p[1] is season_ids else whole)]
        if len(kept) < len(out):
            print(f"[HUNT] {ser.get('title')} S{sn:02d}: {len(out) - len(kept)} pack(s) left out, Sonarr would put them over files you have")
        out = kept
    if not out:
        return None
    # torrents by seeders, or a usenet copy; the better quality first among those that will finish
    return max(out, key=lambda p: (id(p[0]) in clean or not (p[0].get("rejections") or []), p[0].get("protocol") == "usenet" or int(p[0].get("seeders") or 0) >= 3,
                                   int(p[0].get("qualityWeight") or 0), int(p[0].get("seeders") or 0)))


HELPER_PROFILE = "Release Hunter - any version"
DIRECT_SHOWS = 4          # shows per run
DIRECT_PUSHES = 40        # episodes per run


def restore_profiles():
    """A show switched to the helper profile while a release was sent goes back to its own, also after a crash."""
    try:
        left = json.loads(db.get_setting("profile_restore", "{}") or "{}")
    except Exception:
        left = {}
    for sid, pid in list(left.items()):
        http_pool.arr_req("sonarr", "PUT", "/api/v3/series/editor", payload={"seriesIds": [int(sid)], "qualityProfileId": int(pid)}, timeout=60)
        got = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(sid)}", timeout=30) or {}
        if int(got.get("qualityProfileId") or 0) == int(pid):
            left.pop(sid)
            db.set_setting("profile_restore", json.dumps(left))
    return not left


def restore_film_profiles():
    """The same for films. -> all back"""
    left = json.loads(db.get_setting("film_profile_restore", "{}") or "{}")
    for mid, pid in list(left.items()):
        http_pool.arr_req("radarr", "PUT", "/api/v3/movie/editor", payload={"movieIds": [int(mid)], "qualityProfileId": int(pid)}, timeout=60)
        if int((http_pool.arr_req("radarr", "GET", f"/api/v3/movie/{int(mid)}", timeout=30) or {}).get("qualityProfileId") or 0) == int(pid):
            left.pop(mid)
            db.set_setting("film_profile_restore", json.dumps(left))
    return not left


def _film_any_version(m, refused):
    """A missing film whose checked releases Radarr refused for your minimum score alone ('Urusei Yatsura OVA 09 ~ Catch the
    Heart', score 0): sent once more while the film is on the helper profile, then back on its own. Penalised formats stay
    out there too. refused: [(release as sent, [reasons], its own name)]. -> the name sent or None"""
    ok = [(r, own) for r, rej, own in refused if rej and all((_RE_CF_MIN.search(x or "") and int(_RE_CF_MIN.search(x).group(1)) >= 0) or _re.search(r"not wanted in profile", x or "", _re.I) for x in rej)]
    if not ok or config.HUNT_DRY_RUN or not restore_film_profiles():
        return None
    mine, helper = int(m["qualityProfileId"]), _helper_profile(m["qualityProfileId"], "radarr")
    if mine == helper:
        return None
    db.set_setting("film_profile_restore", json.dumps({str(int(m["id"])): mine}))
    try:
        http_pool.arr_req("radarr", "PUT", "/api/v3/movie/editor", payload={"movieIds": [int(m["id"])], "qualityProfileId": helper}, timeout=60)
        for r, own in ok[:PUSH_TRIES]:
            if _push("radarr", r, {"tmdbId": m.get("tmdbId"), "imdbId": m.get("imdbId")})[0]:
                return arrs.pushed_as(r["title"], own)
    finally:
        restore_film_profiles()
    return None


def _helper_profile(base_id, arr="sonarr"):
    """The Sonarr quality profile the direct route sends through: your own with its minimum score at 0 and every quality
    allowed. Penalised formats (raws, AV1) keep their negative scores, so they stay out. Made once. -> id"""
    all_p = http_pool.arr_req(arr, "GET", "/api/v3/qualityprofile", timeout=30) or []
    hit = next((p for p in all_p if p.get("name") == HELPER_PROFILE), None)
    if hit:
        return int(hit["id"])
    p = json.loads(json.dumps(next(p for p in all_p if int(p["id"]) == int(base_id))))
    p.pop("id", None)
    p.update({"name": HELPER_PROFILE, "minFormatScore": 0})
    for q in p.get("items") or []:
        q["allowed"] = True
        for x in q.get("items") or []:
            x["allowed"] = True
    return int((http_pool.arr_req(arr, "POST", "/api/v3/qualityprofile", payload=p, timeout=30) or {})["id"])


DIRECT_ROUNDS = 4


def _release_group_of(t):
    """'[Moozzi2] Yawara! - 05' -> 'moozzi2', 'Yawara - 005 (DVD 480p) (Live-eviL) (NakamaSub)' -> 'nakamasub', else the name itself"""
    t = str(t or "").strip()
    m = _re.match(r"\[([^\]]{2,40})\]", t) or _re.search(r"-([A-Za-z][A-Za-z0-9]{2,20})$", _re.sub(r"\.(?:mkv|mp4|avi)$", "", t)) or _re.search(r"\(([A-Za-z][\w-]{2,30})\)$", t)
    return (m.group(1) if m else t).lower()


# 'Hello.World.2019.1080p.BDRip.AC-3.x265', a film, was read as episode 3 of Another World
_RE_AUDIO_TAG = _re.compile(r"(?<![A-Za-z0-9])(?:E-?AC-?3|AC-?3|DD[P+]?[ .]?[257][ .][01]|DTS(?:-?HD)?(?:[ .-]?MA)?(?:[ .]?[257][ .][01])?|(?:AAC|FLAC|OPUS|PCM|TrueHD)[ .]?[1257][ .][01])(?![A-Za-z0-9])", _re.I)


def _direct_picks(res, ser, missing, all_eps, tgt, failed, used):
    """One release per missing episode out of Prowlarr's own results. The number is the episode of the season whose title
    the name carries, else the show's absolute number. Nothing is taken on a name that isn't exactly this show's.
    missing: {episode id: episode}. -> {episode id: release}"""
    best = {}
    seasons = sorted({int(e["seasonNumber"]) for e in missing.values()})
    for r in res:
        t = r.get("title") or ""
        if not (r.get("downloadUrl") or r.get("magnetUrl")) or t in failed or _norm_rel(t) in used or _RE_RAWS.search(t) or _re.search(r"\bAV1\b", t, _re.I):
            continue
        if any("crc:" + m.upper() in used for m in _RE_CRC.findall(t)) or _RE_SUBS_ONLY.search(t) or _foreign_only(t) or not _alive(r):
            continue
        if _re.search(r"\b(?:batch|complete)\b", t, _re.I) or _episode_range(t):
            continue   # 'Getter Robo Go - Batch 1 (Episode 01 ~ 14)' is no episode 1
        ep, own = None, _own_title_season(t, ser)
        plain = _RE_AUDIO_TAG.sub(" ", t)
        if own:
            num = _own_title_number(plain)
            if num and num[0] == num[1] and int(r.get("size") or 0) >= 40e6:
                ep = next((e for e in missing.values() if int(e["seasonNumber"]) == own and int(e["episodeNumber"]) == num[0]), None)
        else:
            probe = dict(r, title=plain, mappedSeriesId=0, rejections=["Unknown Series"])
            hits = [e for e in (_unknown_single(probe, sn, all_eps, ser, tgt) for sn in seasons) if e]
            ep = hits[0] if len(hits) == 1 else None
        if not ep or int(ep["id"]) not in missing or _too_heavy(r, ser, 1):
            continue
        rank = (r.get("protocol") == "usenet" or int(r.get("seeders") or 0) >= 3, bool(_re.search(r"dual|multi", t, _re.I)), int(r.get("size") or 0))
        if int(ep["id"]) not in best or rank > best[int(ep["id"])][0]:
            best[int(ep["id"])] = (rank, r)
    return {i: r for i, (_, r) in best.items()}


def _plain_norm(t):
    """Normalised without accents: 'Pokémon' and 'Pokemon' are one name. -> str"""
    return parser.norm_title("".join(c for c in unicodedata.normalize("NFKD", str(t or "")) if not unicodedata.combining(c)))


def _telling_title(e, all_eps):
    """The episode's title, normalised, when it can only be this one: two words or more, no 'Episode 12', no other
    episode's. -> str or ''"""
    t = _plain_norm(e.get("title"))
    if len(t.split()) < 2 or len(t) < 9 or _re.match(r"(?:episode|part|chapter|tba|movie|special)\b", t):
        return ""
    return "" if sum(1 for x in all_eps if _plain_norm(x.get("title")) == t) > 1 else t


def _by_episode_title(res, ser, missing, all_eps, tgt, failed, used):
    """Releases that carry the show's name and the missing episode's own title: 'Pokemon S08E09 Vanity affair 1080p' among
    1,400 episodes, where a search for the show's name lists only some. A season and number in the name must be this
    episode's. -> {episode id: release}"""
    names = [f" {n} " for n in {_plain_norm(_re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in [tgt.get("title")] + list(tgt.get("alt_titles") or [])} if len(n) >= 4]
    want = {i: t for i, t in ((i, _telling_title(e, all_eps)) for i, e in missing.items()) if t}
    best = {}
    for r in res:
        t = r.get("title") or ""
        if not (r.get("downloadUrl") or r.get("magnetUrl")) or t in failed or _norm_rel(t) in used or _RE_RAWS.search(t) or _re.search(r"\bAV1\b", t, _re.I):
            continue
        if any("crc:" + m.upper() in used for m in _RE_CRC.findall(t)) or _RE_SUBS_ONLY.search(t) or _foreign_only(t) or not _alive(r) or _episode_range(t):
            continue
        flat = f" {_plain_norm(_re.sub(r'[._]', ' ', t))} "
        if int(r.get("size") or 0) < 40e6 or not any(n in flat for n in names):
            continue
        hits = [i for i, x in want.items() if f" {x} " in flat]
        if len(hits) != 1 or _too_heavy(r, ser, 1):
            continue
        e = missing[hits[0]]
        tag = _re.search(r"\bS(\d{1,2})[ ._]?E(\d{1,4})\b|(?<!\d)(\d{1,2})x(\d{2,3})(?!\d)", t, _re.I)
        if tag and (int(tag.group(1) or tag.group(3)), int(tag.group(2) or tag.group(4))) != (int(e["seasonNumber"]), int(e["episodeNumber"])):
            continue
        rank = (r.get("protocol") == "usenet" or int(r.get("seeders") or 0) >= 3, bool(tag), int((_re.search(r"\b(\d{3,4})p\b", t) or [0, 0])[1]), int(r.get("size") or 0))
        if hits[0] not in best or rank > best[hits[0]][0]:
            best[hits[0]] = (rank, r)
    return {i: r for i, (_, r) in best.items()}


def _a_film_by_name(t, ser, sn):
    """The release's whole name is a film's and nothing else's: 'Hello World S01 (2019)' was taken for season 1 of 'Another World',
    the three shorts made beside that film. An indexer writes the 'S01' itself. -> the film's title or ''"""
    from . import animedb
    head = _re.split(r"\s(?:S\d{1,2}|Season\s?\d{1,2})\b|\s?[\[(]|\s-\s*\d", _re.sub(r"^\s*\[[^\]]*\]\s*", "", parser.bracket_group(t)))[0]
    hits = [x for x in animedb.lookup_title(head) if x.get("anidb_id")] if len(parser.norm_title(head)) >= 4 else []
    if not hits or any(str(x.get("type") or "").upper() != "MOVIE" for x in hits):
        return ""
    try:
        mappings.MAPPINGS.refresh_if_needed()
        here = {int(h[0]) for ep in (1, 2) for h in mappings.MAPPINGS.resolve_episode(tvdb_id=ser.get("tvdbId"), season=int(sn), episode=ep, media_type="show") or []}
    except Exception:
        here = set()
    return hits[0]["title"] if here and not here & {int(x["anidb_id"]) for x in hits} else ""


def _direct_packs(res, ser, sn, size_sn, all_eps, tgt, failed, used, gb):
    """Packs of this season out of Prowlarr's own results, best first: '[Tsundere] Asu no Yoichi! S01 [DVDRip ...]' for Samurai
    Harem. The name is exactly the show's (or the season's own) and the numbers, if any, are the whole season. -> [release]"""
    single = len({int(e.get("seasonNumber") or 0) for e in all_eps} - {0}) == 1
    out = []
    for r in res:
        t = r.get("title") or ""
        gig = int(r.get("size") or 0) / 1e9
        if not (r.get("downloadUrl") or r.get("magnetUrl")) or t in failed or _norm_rel(t) in used or not _alive(r) or gig > gb or gig * 1000 < 25 * size_sn:
            continue
        if _RE_RAWS.search(t) or _re.search(r"\bAV1\b|\bmoozzi2\b|\.par2|\.part?\d+|\.rar|\.r\d\d\b|\[\d+/\d+\]", t, _re.I) or _not_a_video(t) or _RE_SUBS_ONLY.search(t) or _foreign_only(t) or _too_heavy(r, ser, size_sn, whole=True):
            continue
        own = _own_title_season(t, ser)
        if own not in (None, sn) or (own is None and not _names_exactly(t, tgt)) or _other_year(t, ser.get("year")):
            continue
        if _a_film_by_name(t, ser, sn):
            continue
        rng = _episode_range(t)
        says = {int(x) for x in _re.findall(r"\b(?:S|Season\s*)0*(\d{1,2})\b(?!\s*E\d)", t, _re.I)}
        if rng and rng != (1, size_sn):
            continue   # part of it, or numbered another way
        if not rng and (parser.parse_anime_filename(t).get("episode") is not None or not (says or _re.search(r"\b(?:batch|complete)\b", t, _re.I))):
            continue
        # a season's own title counts its episodes from 1 again: 'Greed Island Final Season 1'
        if says and not (says == {sn} and own is None) and not (own == sn and says <= {1, sn}):
            continue
        if own is None and not says and not (single or sn == 1):
            continue
        out.append(((r.get("protocol") == "usenet" or int(r.get("seeders") or 0) >= 3, bool(_re.search(r"dual|multi", t, _re.I)), int(r.get("seeders") or 0), gig), r))
    return [r for _, r in sorted(out, key=lambda x: x[0], reverse=True)]


def _own_title_searches(ser, seasons, most=3):
    """The own titles of the seasons with gaps, one each: 'Hunter x Hunter' alone finds 2000 releases of the 2011 series and
    few of 'Hunter x Hunter Greed Island Final'. The show's name with the season's words, else the longest title. -> [query]"""
    base, out = parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", (ser or {}).get("title") or "")), []
    names = _season_titles(ser)
    for sn in sorted(seasons):
        own = sorted((n for n, x in names.items() if x == sn and n.isascii()), key=lambda n: (not n.startswith(base + " "), len(n)))
        if own:
            out.append(own[0])
    return out[:most]


def _readable_name(ser, e, maps=None):
    """The show's name as Sonarr reads it back to this very show: plain 'Hunter x Hunter - S02E01' is the 2011 series to
    it, 'Hunter x Hunter (1999) - S02E01' the one with the gap. -> name"""
    maps = maps or _sonarr_maps_to
    t = ser.get("title") or ""
    for n in [t] + ([f"{t} ({ser['year']})"] if ser.get("year") and not _re.search(r"\(\d{4}\)\s*$", t) else []) + [a.get("title") or "" for a in (ser.get("alternateTitles") or [])[:6]]:
        if n and maps(f"[Hunter] {n} - S{int(e['seasonNumber']):02d}E{int(e['episodeNumber']):02d} [DVD 480p]", int(ser["id"]), [int(e["id"])]):
            return n
    return t


def direct_fill(now, report):
    """Episodes Sonarr's own search can't see: it asks the indexers for 'Kinnikuman 27', the files are called
    '[HnG Muscle Subs] Kinnikuman 027 (DVD)'. Prowlarr is searched by the show's name (and by the names of the groups that
    turn up), each file matched by its number, and sent to Sonarr under a name it can read, through the helper profile."""
    if db.get_setting("hunt_fill_any", "true").lower() != "true" or config.HUNT_DRY_RUN or not restore_profiles():
        return
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - FALLBACK_AFTER_DAYS * _DAY))
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}
    queued = {int(x["episodeId"]) for x in q.get("records") or [] if x.get("episodeId")}
    shows, series = {}, {}
    for kind, ep in _sonarr_wanted():
        if kind == "missing" and ep.get("monitored") and int(ep["id"]) not in queued and int(ep.get("seasonNumber") or 0) > 0 and "" < str(ep.get("airDateUtc") or "") <= old:
            shows.setdefault(int(ep["seriesId"]), {})[int(ep["id"])] = ep
            series[int(ep["seriesId"])] = ep.get("series") or {}
    left, done, gb = DIRECT_PUSHES, 0, _fill_budget_gb()
    for sid in sorted(shows, key=lambda s: -len(shows[s])):
        ser, missing, key = series[sid], shows[sid], f"sonarr:direct:{sid}"
        if left <= 0 or done >= DIRECT_SHOWS:
            break
        if not _due(key, now, missing=True):
            continue
        done += 1
        gated = _language_gated("sonarr", ser.get("qualityProfileId"))   # a dub-only show: only what says it is dubbed
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or ser
        title, all_eps = ser.get("title") or "", http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []
        tgt = {"title": title, "alt_titles": [a.get("title") for a in ser.get("alternateTitles") or []] + _main_titles(tvdb_id=ser.get("tvdbId")), "tvdb_id": ser.get("tvdbId")}
        used, res, failed = _imported_titles(sid), {}, _Names()
        for eid in missing:   # broken copies are remembered per episode: the other version of it is next ('DVD' / 'DVD-x264')
            failed |= _sent_and_failed(f"sonarr:ep:{eid}")
        failed = _Names(failed)
        failed.families = raw_families()
        try:
            for ask in _queries([title] + tgt["alt_titles"][len(ser.get("alternateTitles") or []):]) + _own_title_searches(ser, {int(e["seasonNumber"]) for e in missing.values()}):
                for r in _prowlarr_search(ask):
                    res.setdefault(r.get("title") or "", r)
            groups = {}
            for t in res:
                m = _re.match(r"\s*\[([^\]]{3,40})\]", t)
                if m and (_names_exactly(t, tgt) or _own_title_season(t, ser)):
                    groups[m.group(1)] = groups.get(m.group(1), 0) + 1
            title2 = _queries([title] + tgt["alt_titles"][len(ser.get("alternateTitles") or []):])[-1]
            for g in sorted(groups, key=lambda g: -groups[g])[:3]:
                for r in _prowlarr_search(f"{g} {title2}"):
                    res.setdefault(r.get("title") or "", r)
            if len(missing) <= 15:      # a few gaps in a long show: each by its own title
                for e in sorted(missing.values(), key=lambda e: _last_hunt(f"sonarr:ep:{e['id']}"))[:8]:
                    if _telling_title(e, all_eps):
                        for r in _prowlarr_search(f"{title} {e['title']}"):
                            res.setdefault(r.get("title") or "", r)
        except Exception as ex:
            report["errors"].append(f"{title}: direct search failed: {telemetry.redact(ex)[:80]}")
        if gated:
            res = {t: r for t, r in res.items() if says_dubbed(t)}
        sent, why, refused, got, show = [], "", set(), set(), ""
        # a dub-only show keeps its own profile: the name it is sent under says 'Dual Audio', as the release does
        with (contextlib.nullcontext() if gated else ova.any_version(ser)):
            for _ in range(DIRECT_ROUNDS):       # what Sonarr refuses from one group (raws), another group may have
                picks = _direct_picks([r for r in res.values() if _release_group_of(r.get("title")) not in refused], ser,
                                      {i: e for i, e in missing.items() if i not in got}, all_eps, tgt, failed, used)
                picks = {**_by_episode_title([r for r in res.values() if _release_group_of(r.get("title")) not in refused], ser,
                                             {i: e for i, e in missing.items() if i not in got and i not in picks}, all_eps, tgt, failed, used), **picks}
                before = len(refused)
                for eid, r in sorted(picks.items(), key=lambda kv: (missing[kv[0]]["seasonNumber"], missing[kv[0]]["episodeNumber"])):
                    if len(sent) >= left:
                        break
                    if _release_group_of(r["title"]) in refused:
                        continue
                    e = missing[eid]
                    m = _re.match(r"\s*\[([^\]]{2,40})\]", r["title"])
                    src = next((x for x in ("BDRip", "BluRay", "WEB-DL", "WEBRip", "HDTV", "DVD") if _re.search(x.replace("-", ".?"), r["title"], _re.I)), "DVD")
                    res_p = next(iter(_re.findall(r"\b(\d{3,4}p)\b", r["title"])), "480p")
                    show = show or _readable_name(ser, e)
                    name = f"[{m.group(1) if m else 'Hunter'}] {show} - S{int(e['seasonNumber']):02d}E{int(e['episodeNumber']):02d} [{src} {res_p}]" + (" [Dual Audio]" if gated else "")
                    ok, rej, _ = _push("sonarr", dict(r, title=name), {"tvdbId": ser.get("tvdbId")})
                    if ok:
                        full = arrs.pushed_as(name, r["title"])
                        sent.append(full)
                        got.add(eid)
                        _log(f"sonarr:ep:{eid}", f"{title} S{int(e['seasonNumber']):02d}E{int(e['episodeNumber']):02d}", now, full, "found on Prowlarr by its number, any version")
                    else:
                        why = why or "; ".join(rej)[:160]
                        if any("Custom Formats" in x for x in rej):
                            refused.add(_release_group_of(r["title"]))
                if len(refused) == before or len(sent) >= left:
                    break
            # what single files leave open: a pack of the season, when at least half of it is missing
            for sn in sorted({int(e["seasonNumber"]) for e in missing.values()}):
                open_ = [e for i, e in missing.items() if i not in got and int(e["seasonNumber"]) == sn]
                size_sn = sum(1 for e in all_eps if int(e.get("seasonNumber") or 0) == sn)
                if len(open_) < max(2, 0.5 * size_sn) or gb <= 0:
                    continue
                for r in _direct_packs(res.values(), ser, sn, size_sn, all_eps, tgt, failed, used, gb)[:DIRECT_ROUNDS]:
                    src = next((x for x in ("BDRip", "BluRay", "WEB-DL", "WEBRip", "HDTV", "DVD") if _re.search(x.replace("-", ".?"), r["title"], _re.I)), "DVD")
                    res_p = next(iter(_re.findall(r"\b(\d{3,4}p)\b", r["title"])), "480p")
                    m = _re.match(r"\s*\[([^\]]{2,40})\]", r["title"])
                    name = f"[{m.group(1) if m else 'Hunter'}] {_readable_name(ser, open_[0])} - S{sn:02d} [{src} {res_p}]" + (" [Dual Audio]" if gated else "")
                    ok, rej, _ = _push("sonarr", dict(r, title=name), {"tvdbId": ser.get("tvdbId")})
                    if ok:
                        gb -= int(r.get("size") or 0) / 1e9
                        full = arrs.pushed_as(name, r["title"])
                        sent.append(full)
                        for e in open_:
                            _log(f"sonarr:ep:{e['id']}", f"{title} S{sn:02d}E{int(e['episodeNumber']):02d}", now, full, "a pack found on Prowlarr by the show's Japanese name, any version")
                        break
                    why = why or "; ".join(rej)[:160]
        left -= len(sent)
        _log(key, f"{title} (direct search)", now, None,   # no 'sent' mark: looked at again tomorrow, when some have failed
             f"{len(sent)} episode(s) found on Prowlarr by number" if sent else f"nothing usable among {len(res)} result(s)" + (f"; Sonarr: {why}" if why else ""), miss=not sent)
        (report["sent"] if sent else report["missed"]).append(f"{title} (direct search): {len(sent)} episode(s)")


def says_dubbed(title):
    """The name says there is English audio ('Pokemon Chronicles 1998 Complete DVD-RIP x264 English Dub'), and no fan or AI
    dub. -> bool"""
    t = _re.sub(r"[._]", " ", str(title or ""))
    return bool(_re.search(r"\beng(?:lish)?[ -]*(?:dub(?:bed)?|audio)\b|\bdual[ -]?audio\b|\b(?:hin|tel|tam|jpn?|ja|ger|ita|spa|fre)\b[^\])]*[+&,/]\s*eng?\b", t, _re.I)) and not _RE_FAKE_DUB.search(str(title or ""))


def _gap_cap(key):
    """How big a pack may be for one missing episode: 12 GB and 3 more for each. A season searched twice for nothing may
    take a bigger one: episode 57 of Legend of the Galactic Heroes comes only in packs of 43 GB. -> GB"""
    with db.db_conn() as c:
        r = c.execute("SELECT misses FROM hunt_log WHERE item_key=?", (key,)).fetchone()
    return 60 if r and int(r[0] or 0) >= 2 else 0


def fill_missing(now, report):
    """Missing episodes nothing in your profile can fill: take any decent version, so the show isn't empty. Sonarr
    upgrades it later when something your profile prefers appears.

    One Sonarr season search per season (packs and single episodes judged together), for seasons whose episodes
    have been out 14+ days, emptiest shows first. Taken, best first by score, quality and seeders:
      1. a season pack for that season, when half the season or more is missing;
      2. otherwise single episodes, one per missing episode;
      3. a complete-series pack Sonarr can't number ('[Fatcatofalltime] Fang of the Sun Dougram (1981) [480p]'),
         grabbed for every episode of a show with a single season, when its name is this show and nothing else.
    Profiles that ask for an audio language (dub-only Pokémon) are never filled with something else."""
    if db.get_setting("hunt_fill_any", "true").lower() != "true":
        return
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - FALLBACK_AFTER_DAYS * _DAY))
    try:
        q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=1000", timeout=60) or {}
        queued = {int(x["episodeId"]) for x in (q.get("records") or []) if x.get("episodeId")}
    except Exception:
        queued = set()
    seasons, series = {}, {}
    for kind, ep in _sonarr_wanted():
        if (kind != "missing" or not ep.get("monitored") or int(ep["id"]) in queued or int(ep.get("seasonNumber") or 0) <= 0
                or not ep.get("airDateUtc") or ep["airDateUtc"] > old):
            continue
        sid = int(ep["seriesId"])
        series[sid] = ep.get("series") or series.get(sid) or {}
        seasons.setdefault((sid, int(ep["seasonNumber"])), []).append(ep)
    def files(sid):
        return int(((series[sid].get("statistics") or {}).get("episodeFileCount")) or 0)
    def deferred(k):
        with db.db_conn() as c:
            r = c.execute("SELECT result FROM hunt_log WHERE item_key=?", (f"sonarr:fill:{k[0]}:{k[1]}",)).fetchone()
        return bool(r and str(r["result"] or "").startswith("deferred:"))
    if db.get_setting("hunt_fill_rules", "") != FILL_RULES:   # new rules: every season is worth another look now
        with db.db_conn() as c:
            c.execute("DELETE FROM hunt_log WHERE item_key LIKE 'sonarr:fill:%'")
        db.set_setting("hunt_fill_rules", FILL_RULES)
    order = sorted((k for k in seasons if _due(f"sonarr:fill:{k[0]}:{k[1]}", now, missing=True)),
                   key=lambda k: (not deferred(k), files(k[0]) > 0, -len(seasons[k]) / max(1, _season_size(*k))))
    done, gb_left, taken = 0, _fill_budget_gb(), set()   # taken: episodes of other seasons a whole-show pack brings
    gb_run = gb_left
    for sid, sn in order:
        if done >= FILL_SEASONS_PER_RUN or gb_left <= 0:
            break
        ser = series[sid]
        title = ser.get("title") or str(sid)
        gated = _language_gated("sonarr", ser.get("qualityProfileId"))   # a dub-only show: only what says it is dubbed
        done += 1
        key, label = f"sonarr:fill:{sid}:{sn}", f"{title} S{sn:02d} (any version)"
        missing = {int(e["episodeNumber"]): e for e in seasons[(sid, sn)] if int(e["id"]) not in taken}
        if not missing:
            done -= 1
            continue
        size_sn = max(1, _season_size(sid, sn))
        sn_years = {int(str(e.get("airDate") or "0")[:4] or 0) for e in config.ttl_cached(
            f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])
            if e.get("seasonNumber") == sn}
        try:
            res = http_pool.arr_req("sonarr", "GET", f"/api/v3/release?seriesId={sid}&seasonNumber={sn}", timeout=240) or []
        except Exception as ex:
            _log(key, label, now, None, f"season search failed: {str(ex)[:80]}")
            continue
        res = [r for r in res if _alive(r) and not _RE_SUBS_ONLY.search(r.get("title") or "") and (not gated or says_dubbed(r.get("title")))]
        cap = _gap_cap(key)
        tgt = {"title": title, "alt_titles": [a.get("title") for a in ser.get("alternateTitles") or []] + _main_titles(tvdb_id=ser.get("tvdbId"))
               + list(audit._anidb_titles(ser.get("tvdbId")) or []), "tvdb_id": ser.get("tvdbId")}
        # Sonarr's mapping alone isn't enough: 'Yandere Dark Elf S01E01 A Girl I Met in Another World' was mapped to
        # Another World (2019). The release has to name this show, and a bundle of several shows/seasons is skipped
        # ('Strike Witches (S1 +S2 + 501st + Movie), Brave Witches (S1 + OVA)').
        # never a release already imported into this show (by title or CRC), the same memory the main pass keeps: the
        # DragsterPS 'Saint Seiya S01'/'S02' packs, imported and remapped long ago, were grabbed again for S01's gaps
        used = _imported_titles(sid)
        res = [r for r in res if _norm_rel(r.get("title") or "") not in used
               and not any("crc:" + m.upper() in used for m in _RE_CRC.findall(r.get("title") or ""))]
        failed = _sent_and_failed(key)
        res = [r for r in res if (r.get("title") or "") not in failed]
        clean = {id(r) for r in res if _any_version_ok(r, pack=bool(r.get("fullSeason") or _episode_range(r.get("title") or "")))}
        # a release refused only for AV1 or a low-ranked group is still better than no copy (your call): it ranks behind
        # every clean one, and fills only what those leave
        ok_ids = clean | {id(r) for r in res if _last_resort_ok(r, ser.get("qualityProfileId"), pack=bool(r.get("fullSeason")))}
        rank = lambda r: (id(r) in clean,) + _any_rank(r)
        mine = [r for r in res if int(r.get("mappedSeriesId") or 0) == sid and r.get("mappedSeasonNumber") == sn and id(r) in ok_ids
                and (audit.release_title_score(r.get("title") or "", tgt) or 0) >= 0.5 and not _bundle(r.get("title") or "")
                and not _other_year(r.get("title") or "", ser.get("year")) and not _too_heavy(r, ser, size_sn)
                and not _other_anime(r.get("title") or "", ser, sn) and not _named_for_another(r.get("title") or "", ser, sn_years) and not _foreign_only(r.get("title") or "")]
        def guard_ok(r, nums):
            # the grab guard's own rules, checked before grabbing rather than refused after ('Hello World and Another
            # World' for the 3-episode Another World)
            eps = [{"season": sn, "episode": n, "absolute": (missing.get(n) or {}).get("absoluteEpisodeNumber"),
                    "title": (missing.get(n) or {}).get("title"), "air_date": (missing.get(n) or {}).get("airDate")} for n in sorted(nums)[:40]]
            try:
                sev, _ = audit.evaluate_grab_rules("sonarr", r.get("title") or "", title, target_year=ser.get("year"),
                                                   target_ids={"tvdb_id": ser.get("tvdbId")}, episodes=eps)
            except Exception:
                sev = ""
            return sev != "blatant"
        # a volume ('Kodocha Vol. 1-4') is no season pack, whatever Sonarr reads
        packs = sorted((r for r in mine if r.get("fullSeason") and not _RE_NOT_SERIES.search(_RE_SEASON_ONLY.sub(" ", r.get("title") or ""))
                        and not _own_season_numbers(r.get("title") or "", ser) and not _too_small_for(r, ser, size_sn)), key=rank, reverse=True)
        singles_clean = {int(n) for r in mine if not r.get("fullSeason") and id(r) in clean for n in r.get("mappedEpisodeNumbers") or []} & set(missing)
        if len(singles_clean) >= 0.5 * len(missing):
            packs = [r for r in packs if id(r) in clean]   # no poor pack while clean episodes cover most of it
        # the best pack that fits what this run may still download: Mazinger Z's 195 GB BD remux pack was picked and
        # then skipped as too large every run, while a 47 GB 1080p pack of the same 92 episodes sat next to it
        best = next((r for r in packs[:5] if guard_ok(r, set(missing))), None)
        best_gb = int((best or {}).get("size") or 0) / 1e9
        if best and best_gb > gb_left and best_gb <= gb_run and len(missing) >= 0.5 * size_sn:
            # the best copy waits for the next run rather than settling for a worse one now: an 'any version' grab
            # below your profile is never upgraded by Sonarr to a better copy that is ALSO below it (Mazinger Z's
            # 195 GB BD remux vs a 47 GB encode), so the first pick is the one you keep
            _log(key, label, now, None, f"deferred: best copy ({best_gb:.0f} GB) waits for room in the next run", miss=False)
            report["missed"].append(f"{label}: deferred to the next run ({best_gb:.0f} GB)")
            continue
        if best and best_gb > gb_run:
            # bigger than any run may take (the downloads drive is shared): the best one that fits
            fits = [r for r in packs if int(r.get("size") or 0) / 1e9 <= gb_left]
            best = next((r for r in fits[:5] if guard_ok(r, set(missing))), None)
        pack = best
        picks, why = [], ""
        all_eps0 = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: [])
        whole = None
        if (pack and id(pack) not in clean) or (not pack and len(missing) >= 5 and len(singles_clean) < len(missing)):
            # an AV1 or low-ranked season pack, or a few scattered episodes ('Saint Seiya [TSHS] episode 039 (VHS HiFi
            # rip)'), only when no ordinary pack of the whole show has them all
            most = min(gb_left, max(cap, 12 + 3 * len(missing)))
            whole = _gap_pack([r for r in res if id(r) in clean], sid, sn, missing, all_eps0, ser, tgt, sn_years, rank, clean, most, guard_ok)
            first = min([int(e.get("seasonNumber") or 0) for e in all_eps0 if int(e.get("seasonNumber") or 0) > 0] or [sn])
            if not whole and sn != first:
                # Sonarr lists a pack numbered through the whole show only under its first season
                try:
                    res1 = [r for r in http_pool.arr_req("sonarr", "GET", f"/api/v3/release?seriesId={sid}&seasonNumber={first}", timeout=240) or []
                            if _alive(r) and _episode_range(r.get("title") or "") and (r.get("title") or "") not in failed
                            and _norm_rel(r.get("title") or "") not in used and _any_version_ok(r, pack=True)]
                    clean |= {id(r) for r in res1}
                    whole = _gap_pack(res1, sid, sn, missing, all_eps0, ser, tgt, sn_years, rank, clean, most, guard_ok)
                except Exception as ex:
                    report["errors"].append(f"{label}: first season search failed: {str(ex)[:80]}")
        if whole:
            picks, why = [whole], "a pack of the whole show, only the missing episodes are imported"
        elif pack and len(missing) >= 0.5 * size_sn:
            picks, why = [(pack, None)], "season pack"
        else:
            covered = set()
            for r in sorted((r for r in mine if not r.get("fullSeason")), key=rank, reverse=True):
                nums = set(int(n) for n in r.get("mappedEpisodeNumbers") or [])
                if nums and nums <= set(missing) and not (nums & covered) and guard_ok(r, nums):
                    picks.append((r, None))
                    covered |= nums
            why = f"{len(picks)} episode release(s)" if picks else ""
        if not picks:
            # 3. a complete pack Sonarr can't number ('Trava - Fist Planet'), or one it can't even tie to a show
            # ('[Various Groups] Getter Robo S01 (1973) 1 - 51' -> Unknown Series): old shows are mostly shared this way
            regular = {int(e.get("seasonNumber") or 0) for e in config.ttl_cached(
                f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])
                if int(e.get("seasonNumber") or 0) > 0}
            if len(missing) >= 0.5 * size_sn:
                loose = [r for r in res if _whole_season_pack(r, sid, sn, size_sn, regular, ser, tgt, sn_years)
                         and guard_ok(r, set(missing)) and not _too_heavy(r, ser, size_sn, whole=True)
                         and not _other_anime(r.get("title") or "", ser, sn) and _pack_score_ok(r.get("title") or "", ser)]
                if loose:
                    all_ids = [int(e["id"]) for e in config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: []) if int(e.get("seasonNumber") or 0) == sn]
                    best = max(loose, key=lambda r: (int(r.get("qualityWeight") or 0), int(r.get("seeders") or 0), -int(r.get("size") or 0)))
                    picks, why = [(best, all_ids)], ("complete pack Sonarr can't number, assigned to the whole season"
                                                     if int(best.get("mappedSeriesId") or 0) == sid else
                                                     "complete pack Sonarr didn't recognise, named exactly for this show and season")
        if not why.startswith("complete pack"):
            # 4. single episodes Sonarr can't tie to a show at all ('[Johnny-englishsubs]_UFO_Robot_Grendizer_31_ S01'),
            # named exactly for this show, numbered, and one of the gaps: grabbed onto that episode
            all_eps = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: [])
            covered = {n for r, ids in picks for n in (r.get("mappedEpisodeNumbers") or [])}
            extra = {}
            for r in sorted(res, key=lambda r: (int(r.get("qualityWeight") or 0), int(r.get("seeders") or 0)), reverse=True):
                ep = _unknown_single(r, sn, all_eps, ser, tgt)
                if not ep or int(ep["episodeNumber"]) not in missing or int(ep["episodeNumber"]) in covered or ep["id"] in extra:
                    continue
                if _too_heavy(r, ser, 1) or _other_anime(r.get("title") or "", ser, sn) or not guard_ok(r, {int(ep["episodeNumber"])}):
                    continue
                extra[ep["id"]] = r
                covered.add(int(ep["episodeNumber"]))
            if extra:
                picks += [(r, [eid]) for eid, r in extra.items()]
                why = (why + " + " if why else "") + f"{len(extra)} episode release(s) Sonarr didn't recognise, named exactly for this show"
        # 5. packs that also hold episodes you have (Saint Seiya 001-114 for S01E34-73, One Outs for E13, E19 and E20):
        # taken for what is still open, when the size is in proportion; the importer leaves out what you have
        got = _numbers_of(picks, missing)
        still = {n: e for n, e in missing.items() if n not in got}
        if still:
            all_eps = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: [])
            p5 = _gap_pack(res, sid, sn, still, all_eps, ser, tgt, sn_years, rank, clean, min(gb_left, max(cap, 12 + 3 * len(still))), guard_ok)
            if p5:
                picks.append(p5)
                why = (why + " + " if why else "") + "a pack for the rest, only the missing episodes are imported"
            else:
                parts = _part_packs(res, sn, still, ser, tgt, sn_years, clean, gb_left, guard_ok,
                                    first=min([int(e.get("seasonNumber") or 0) for e in all_eps if int(e.get("seasonNumber") or 0) > 0] or [1]))
                if parts:
                    over = _replaces(sid, ser, all_eps)
                    held = lambda t: [e for e in all_eps if int(e.get("seasonNumber") or 0) == sn and t[0] <= int(e.get("episodeNumber") or 0) <= t[1]]
                    parts = [p for p in parts if not over(p[0], held(_episode_range(p[0].get("title") or "")))]
                if parts:
                    picks += parts
                    why = (why + " + " if why else "") + f"{len(parts)} pack(s) of a stretch of the season"
        # 6. the season under a title of its own, counted from 1 (Kinnikuman S02 = 'Scramble for the Throne')
        got = _numbers_of(picks, missing)
        still = {n: e for n, e in missing.items() if n not in got}
        if still:
            all_eps = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])
            named = _own_title_picks(res, sn, still, all_eps, ser, clean, guard_ok, gb_left)
            if named:
                picks += named
                why = (why + " + " if why else "") + f"{len(named)} release(s) under this season's own title"
        if not picks:
            _log(key, label, now, None, f"nothing usable in any version ({len(res)} result(s))")
            report["missed"].append(f"{label}: nothing usable in any version")
            continue
        sent, sent_picks = [], []
        for r, ep_ids in picks:
            gb = int(r.get("size") or 0) / 1e9
            if gb > gb_left:
                continue
            body = {"guid": r.get("guid"), "indexerId": r.get("indexerId") or 0}
            if ep_ids:
                body.update({"shouldOverride": True, "seriesId": sid, "episodeIds": ep_ids,
                             "quality": r.get("quality"), "languages": r.get("languages") or []})
            if not config.HUNT_DRY_RUN:
                try:
                    http_pool.arr_req("sonarr", "POST", "/api/v3/release", payload=body, timeout=60)
                except Exception as ex:
                    report["errors"].append(f"{label}: grab failed: {str(ex)[:80]}")
                    continue
            gb_left -= gb
            sent.append(r.get("title") or "")
            sent_picks.append((r, ep_ids))
            taken |= set(ep_ids or [])
        if sent:
            msg = (f"any version ({why}): " + " | ".join(t[:90] for t in sent[:3]) + (f" (+{len(sent) - 3} more)" if len(sent) > 3 else "")
                   + ". Sonarr upgrades it when something your profile prefers appears")
            _log(key, label, now, sent[0], msg)
            # only the episodes these releases hold: 7 single episodes once marked all 125 missing Kinnikuman ones as sent
            for n in _numbers_of(sent_picks, missing):
                _log(f"sonarr:ep:{missing[n]['id']}", label, now, sent[0], "covered by " + msg[:150])
            report["sent"].append(f"{label}: {msg}")
        else:
            _log(key, label, now, None, "deferred: usable release(s) wait for room in the next run's download budget", miss=False)


FILL_FREE_RESERVE_GB = 400   # left free on the downloads drive (SABnzbd itself pauses below 260 GB)
FILL_RUN_CAP_GB = 600         # at most per run, however much is free


def _fill_budget_gb():
    """What this run may download: the downloads drive's free space minus a reserve, capped per run. Free space
    comes from Sonarr's own view of /downloads. -> GB"""
    free = None
    try:
        for d in http_pool.arr_req("sonarr", "GET", "/api/v3/diskspace", timeout=30) or []:
            if str(d.get("path") or "").rstrip("/") == "/downloads":
                free = float(d.get("freeSpace") or 0) / 1e9
    except Exception:
        pass
    if free is None:
        return float(FILL_MAX_GB_PER_RUN)
    return max(0.0, min(FILL_RUN_CAP_GB, free - FILL_FREE_RESERVE_GB))


def _season_size(series_id, season):
    eps = config.ttl_cached(f"sonarr_eps:{series_id}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=60) or [])
    return sum(1 for e in eps if e.get("seasonNumber") == season)


def _turn(key):
    """Whose turn it is among one show's specials: those left out last time first, then the longest waiting."""
    with db.db_conn() as c:
        r = c.execute("SELECT last_hunt, result FROM hunt_log WHERE item_key=?", (key,)).fetchone()
    return (0 if not r or str(r["result"] or "").startswith("deferred:") else 1, int(r["last_hunt"] or 0) if r else 0)


def _last_hunt(key):
    with db.db_conn() as c:
        r = c.execute("SELECT last_hunt FROM hunt_log WHERE item_key=?", (key,)).fetchone()
    return int(r["last_hunt"] or 0) if r else 0


# ------------------------------------------------------------------------------------------------ Radarr
_FILM_TAGS = (r"\b(?:UHD|BD[ ._-]?Remux|Blu-?Ray|BD(?:[ ._-]?Rip)?|WEB-?DL|WEB-?Rip|WEB|HDTV|DVD-?Rip|DVD)(?=\b|\d{3})", r"\bRemux\b",
              r"\b(?:HEVC|AVC|AV1|XviD|DivX|[xh][ .]?26[45])\b", r"\bHi10P?\b|\b(?:10|8)[ -]?bits?\b", r"\bHDR(?:10)?\b",
              r"\b(?:FLAC|TrueHD|DTS(?:-HD(?:[ .]MA)?)?|E?AC-?3|DDP?[ .]?[257]\.1|DDP?|AAC|Opus)\b", r"\bDual[ ._-]?Audio\b")


def _film_clean_title(rel_title, title, year):
    """The release under a name Radarr reads: 'Title (Year) 1080p BluRay FLAC-Group'. The year used to go last, behind the
    quality, where Radarr doesn't see it: only releases without any tags were recognised, and those were refused as
    quality 'Unknown' ('[Doki] Shakugan no Shana - The Movie [1920x1080 Hi10P BD FLAC]' never came through)."""
    t = _re.sub(r"_", " ", rel_title or "")
    m = _re.search(r"(?<!\d)(2160|1080|720|576|540|480)[pi]\b|\d{3,4}\s?[x×]\s?(2160|1080|1036|1040|816|804|800|720|576|540|480)\b", t, _re.I)
    h = int(m.group(1) or m.group(2)) if m else 0
    res = "" if not h else f"{next(r for r in (2160, 1080, 720, 576, 480) if h > {2160: 1080, 1080: 720, 720: 576, 576: 480, 480: 0}[r])}p"
    tags = [x.group(0) for x in (_re.search(p, t, _re.I) for p in _FILM_TAGS) if x]
    remux = any("remux" in x.lower() for x in tags)
    tags = ["x264" if x.upper() == "AVC" and not remux else "Dual Audio" if x.lower().startswith("dual") else x for x in tags]   # 'BluRay AVC' reads as a raw disc
    tags = ["BluRay" if _re.fullmatch(r"(?i)BD(?:[ ._-]?Rip)?|Blu-?Ray", x) else "BluRay Remux" if _re.fullmatch(r"(?i)BD[ ._-]?Remux", x) else x for x in tags]
    grp = parser.parse_anime_filename(rel_title or "").get("group") or ""
    if not _re.fullmatch(r"[A-Za-z][\w.&]{1,24}", grp) or _re.fullmatch(r"(?i)DL|Rip|HD|MA|Audio|[xh]?26[45]|[0-9A-F]{8}", grp):
        grp = ""
    return " ".join(x for x in [f"{title} ({year})" if year else title, res] + tags if x) + (f"-{grp}" if grp else "")


def _certain_film(rel_title, m, own_names, size):
    """Radarr doesn't recognise the name itself, so nothing but these checks stands behind it: big enough to be the film
    (3 MB a minute: no subtitle file or bonus clips), one film only, the number its title ends in ('Silent Möbius 2'),
    and no other title words left over ('Nadia: ... - Nautilus Story' is not the film). -> bool"""
    if int(m.get("runtime") or 0) and int(size or 0) < 3e6 * int(m["runtime"]):
        return False
    core = _re.sub(r"\[[^\]]*\]", " ", _re.sub(r"[._]", " ", rel_title or ""))
    names = " ".join(own_names)
    if _re.search(r"\b(?:extras|bonus|trailers?|nc(?:op|ed)|soundtrack|ost)\b", core, _re.I) or (_re.search(r"\w\W*\s\+\s*[A-Z]\w{2,}", core) and "+" not in names):
        return False
    if _re.search(r"\bE\d{2}", core) or _re.search(r"\s-\s*\d{2,3}(?:v\d)?\s*(?:[\[(|/]|$)", core.strip()):
        return False   # an episode ('...Seiran.Three.2019.E041080p...' for the film 'Seiran 1'; '... Gekitotsu - 02 | Legend of ...')
    front = _re.split(r"(?i)\b\d{3,4}[pix]\d*\b|\b(?:bd|dvd|web|blu)", core.strip(), maxsplit=1)[0]
    ours = set(_re.findall(r"\d+", names)) | {str(y + d) for y in audit.movie_years(m) for d in (-1, 0, 1)}
    if any(x not in ours for x in _re.findall(r"(?<!\d)\d{3,4}(?!\d)", front)):
        return False   # 'Space.Battleship.Yamato.2199-18-SUB' is not the film of 1977
    n = _re.search(r"\s(\d{2})(?:v\d)?\s*(?:[\[(]|$)", core.strip())
    if n and n.group(1) not in ours:
        return False   # '[EG]Giant Robo ... Stood Still 07(1080p 10bit)'
    last = _re.search(r"\b(\d{1,2}|ii|iii|iv|v|vi)\s*$", str(m.get("title") or ""), _re.I)
    if last:
        n = _ROMAN.get(last.group(1).lower()) or int(last.group(1))
        said = {_ROMAN.get(x) or int(x) for x in _re.findall(r"\b(\d{1,2}|ii|iii|iv|v|vi)\b", _re.split(r"(?i)\b(?:\d{3,4}p|bd|dvd|web|blu)", core)[0].lower()) if x in _ROMAN or x.isdigit()}
        words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
        said |= {words[w] for w in core.lower().split() if w in words}
        if n not in said and (n > 1 or said):
            return False
    df = audit._title_df()
    own = set().union(*[audit._title_tokens(n) for n in own_names if n]) if own_names else set()
    head = _re.split(r"\s*[\[(]|\s+(?:19|20)\d\d\b|\s+\d{3,4}p\b|\s+(?:DVD|BD|BluRay|Blu-ray|WEB)", core.strip(), maxsplit=1, flags=_re.I)[0]
    return not any(audit._word_weight(w, df) >= 1.0 and len(w) > 3 and not _RE_FILM_WORD.fullmatch(w) for w in audit._title_tokens(head) - own)


_RE_FILM_OVERRIDABLE = _re.compile(r"unknown is not wanted|unknown movie|unable to (?:identify|parse|find)|movie wasn't requested|wrong movie", _re.I)


def _film_override(m, titles, dry=False):
    """Any version of a film that is missing: Radarr's own search, then 'download anyway' for the first of the releases
    checked above (_certain_film, best first) that Radarr refused only for the minimum score, a quality it can't read
    or a name it can't place. -> release title or None"""
    norm = lambda t: " ".join(parser.norm_title(_re.sub(rf"\b(?:{'|'.join(map(str, audit.movie_years(m) or {0}))})\b", " ", t or "")).split())   # some indexers put the year into names
    res = {}
    for r in _interactive("radarr", f"movieId={int(m['id'])}"):
        res.setdefault(norm(r.get("title")), r)
    for t in titles:
        r = res.get(norm(t))
        if not r or not _alive(r) or int(r.get("customFormatScore") or 0) < 0:
            continue
        if int(r.get("mappedMovieId") or 0) not in (0, int(m["id"])):
            continue   # Radarr knows the name, as another film of yours
        rej = [x.get("reason") if isinstance(x, dict) else str(x) for x in r.get("rejections") or []]
        if any(not (_RE_FILM_OVERRIDABLE.search(x or "") or _RE_CF_MIN.search(x or "")) for x in rej):
            continue
        if not dry:
            q = r.get("quality") or {}
            if not (q.get("quality") or {}).get("id"):   # no quality in the name: DVD until Radarr reads the file itself
                q = {"quality": {"id": 2, "name": "DVD"}, "revision": {"version": 1, "real": 0, "isRepack": False}}
            http_pool.arr_req("radarr", "POST", "/api/v3/release", payload={
                "guid": r.get("guid"), "indexerId": r.get("indexerId") or 0, "shouldOverride": True, "movieId": int(m["id"]),
                "quality": q, "languages": r.get("languages") or []}, timeout=60)
        return r.get("title")
    return None


def _main_words(title):
    return {w for w in parser.norm_title(title).split() if len(w) >= 3 or w.isdigit()} - {"the", "movie", "film"}


def _radarr_wanted():
    movies = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []
    out = []
    for m in movies:
        if not m.get("monitored") or not m.get("isAvailable"):
            continue
        if not m.get("hasFile"):
            out.append(("missing", m))
        elif (m.get("movieFile") or {}).get("qualityCutoffNotMet"):
            out.append(("cutoff", m))
    return out


_RE_SUBS_ONLY = _re.compile(r"\b(?:subs?|subtitles?)[\s._-]*only\b|\bsubtitles?[\s._-]*(?:pack|files?)\b|\bsrt[\s._-]*only\b", _re.I)
_RE_SERIES_MARK = _re.compile(r"\bS\d{1,2}(?:E\d{1,4})?\b|\bseason\s*\d|\b\d{1,3}\s*[-~]\s*\d{1,3}\b|\bcomplete\b|\bbatch\b|\bepisodes?\s*\d", _re.I)
_RE_INSTALMENT = _re.compile(r"\b(act|chapter|part|vol(?:ume)?|intrigue|collision|seiran|movie|film)[\s._-]*(\d{1,2}|[ivx]{1,4})\b", _re.I)
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}


def _instalments(text):
    out = {}
    for m in _RE_INSTALMENT.finditer(text or ""):
        n = m.group(2).lower()
        out.setdefault(m.group(1).lower()[:4], set()).add(int(n) if n.isdigit() else _ROMAN.get(n, 0))
    return out


def _own_numbers(rel_title):
    """The numbers of a release name that can count something: not its year, size, audio channels, codec, bit depth,
    version or checksum. The '1' of 'TrueHD.5.1' passed for 'Part 1', and Penguindrum's Part 2 came in as Part 1. -> [str]"""
    t = _re.sub(r"\[[0-9A-Fa-f]{8}\]|\b(?:19|20)\d\d\b|\b\d{3,4}\s?[x×]\s?\d{3,4}\b|\b\d{3,4}[pi]\b|\b[xh][. ]?26[45]\b|\b(?:8|10|12)[ -]?bits?\b|\bHi10p?\b"
                r"|(?<!\d)[1-9][._ ][01](?!\d)|\bv\d\b|\b(?:AC|MP)-?[34]\b|\b[48]K\b", " ", (rel_title or "").replace("_", " "), flags=_re.I)
    return _re.findall(r"\d+", t)


def _movie_title_ok(rel_title, m, names):
    """Strict: the release names THIS movie. Radarr's own titles only (AniDB titles found it, they don't vouch for
    it), most of the movie's distinctive words present, its instalment number matching, no series/batch markers.
    -> score 0..1 (0 = not this movie)"""
    if _RE_SUBS_ONLY.search(rel_title) or _RE_SERIES_MARK.search(_re.sub(r"\b(19|20)\d\d\b", " ", rel_title)):
        return 0.0
    df = audit._title_df()
    rel_tok = audit._title_tokens(_re.sub(r"\[[^\]]*\]", " ", rel_title))
    best = 0.0
    short = _short_title(names[0]) if names else ""   # 'Area 88 - Act 3' is 'Area 88 Act III: Burning Mirage'
    for n in list(names) + ([short] if _instalments(short) else []):
        nt = audit._title_tokens(n)
        if not nt:
            continue
        w = {t: audit._word_weight(t, df) for t in nt}
        cover = sum(w[t] for t in nt if t in rel_tok) / sum(w.values())
        best = max(best, cover)
    if best < 0.75:
        return 0.0
    want, got = _instalments(" ".join(names[:1])), _instalments(rel_title)
    for k, nums in want.items():
        if k in got and not (got[k] & nums):
            return 0.0
        if k not in got and not any(x in {int(d) for d in _own_numbers(rel_title)} for x in nums if x):
            return 0.0
    known = {x for n in names for k, nums in _instalments(n).items() if k in ("movi", "film") for x in nums}
    said = got.get("movi", set()) | got.get("film", set())
    if known and said and not (known & said):
        return 0.0   # 'Tenchi Muyo! In Love Movie 1' for Tenchi Forever!, also known as 'The Movie 3 - In Love 2'
    for k, nums in got.items():
        if k in ("act", "chap", "part", "vol") and k not in want:
            return 0.0
    ry, year = parser.extract_source_year(rel_title), m.get("year")
    generic = not any(audit._word_weight(t, df) >= 1.0 and len(t) > 3 for t in audit._title_tokens(names[0] if names else ""))
    if generic and not (ry and year and any(abs(int(ry) - y) <= 1 for y in audit.movie_years(m))):
        return 0.0
    return best


_RE_FILM_WORD = _re.compile(r"\b(?:movie|film|gekijou?-?ban|gekij[oō]u?ban|theatrical|motion\s+picture)\b|劇場版", _re.I)
_RE_FILM_PACK = _re.compile(r"\b(?:movies|films|collection|trilogy|movie\s*\d\s*[-~+&]\s*\d)\b", _re.I)


def _is_the_tv_show(rel_title, m):
    """A film is often named exactly like its series: 'Future Boy Conan [neo1024] [DVD h264]' is the 1978 show, not the
    1979 film, and 'Nadia The secret of Blue Water (1990)' the show, not the 1991 film. When the name in front of the
    first tag is a TV series' own title, the release has to say it is the film: by a word, or by the film's year when
    the series is from another one. -> bool"""
    t = _re.sub(r"[._]", " ", _re.sub(r"^\s*\[[^\]]*\]\s*", "", rel_title or ""))
    if _RE_FILM_WORD.search(t):
        return False
    core = _re.split(r"\s*[\[(]|\s+(?:19|20)\d\d\b|\s+\d{3,4}p\b|\s+(?:DVD|BD|BluRay|WEB)", t, maxsplit=1, flags=_re.I)[0].strip(" -")
    try:
        from . import animedb   # each of its names: '[DB] Mirai Shounen Conan | Future Boy Conan [Dual Audio 10bit BD1080p]'
        found = [x for c in _re.split(r"\s+[|/]\s+", core) for x in animedb.lookup_title(c.strip(" -"))]
    except Exception:
        return False
    tv = [x for x in found if str(x.get("type") or "").upper() in ("TV", "ONA")]
    if not tv:
        return False
    # 'GQuuuuuuX -Beginning-' is a synonym of the series too, but 'Beginning' stands in the film's title only
    words = lambda x: set(parser.norm_title(x).split())
    if any((words(core) & words(x.get("title") or "")) - set().union(*[words(y.get("title") or "") for y in tv])
           for x in found if str(x.get("type") or "").upper() == "MOVIE"):
        return False
    ry, year = parser.extract_source_year(rel_title), int(m.get("year") or 0)
    return not (ry and year and int(ry) == year and all(int(x.get("year") or 0) != year for x in tv))


_RE_CAM = _re.compile(r"\b(?:hd-?)?cam(?:-?rip)?\b|\bhd-?ts\b|\btele-?sync\b", _re.I)
_RE_MANY = _re.compile(r"\b(?:shorts|specials|ovas|oads|all\s+special)\b", _re.I)


def _mostly_other_words(rel_title, own_names):
    """The film's words are in the name, but the name is mostly another title: 'The.Tunnel.to.Summer.the.Exit.of.
    Goodbyes.2022' for 'The Summer' (2023). Any alias part ('A / B', 'A | B') that is this film is enough. -> bool"""
    t = _re.sub(r"[._]", " ", _re.sub(r"^\s*\[[^\]]*\]\s*", "", rel_title or ""))
    df, own = audit._title_df(), set()
    for n in own_names:
        own |= audit._title_tokens(n)
    worst = False
    for seg in _re.split(r"\s+[/|]\s+", t):
        core = _re.split(r"\s*[\[(]|\s+(?:19|20)\d\d\b|\s+\d{3,4}p\b|\s+(?:DVD|BD|BluRay|Blu-ray|WEB)", seg, maxsplit=1, flags=_re.I)[0]
        tok = audit._title_tokens(core)
        if not tok:
            continue
        w = {x: audit._word_weight(x, df) for x in tok}
        if sum(w[x] for x in tok & own) / sum(w.values()) >= 0.5:
            return False
        worst = True
    return worst


def _film_release_ok(t, m, own_names):
    """Checks the title words can't make: no subtitle files, trailers or releases made only for other-language viewers,
    no pack of several films (one film is one file), and not the TV series of the same name. -> bool"""
    if _not_a_video(t, m.get("title") or "") or _foreign_only(t):
        return False
    names, spaced = " ".join(own_names), _re.sub(r"[._]", " ", t)
    if _RE_CAM.search(spaced) or (_RE_MANY.search(spaced) and not _RE_MANY.search(names)) or _mostly_other_words(t, own_names):
        return False   # filmed in a cinema; the show's shorts, specials or OVAs together; another title
    if _re.search(r"\b(?:act|part|vol(?:ume)?|chapter)s?\W*\d\s*(?:&(?:amp;|#?38;)?|\+|and|~)\s*\d\b", spaced, _re.I):
        return False   # 'Area 88 - Act 1 & 2'
    if _RE_FILM_PACK.search(spaced) and not _RE_FILM_PACK.search(names):
        return False
    return not _is_the_tv_show(t, m)


def _own_search_ok(t, m, own_names):
    """The same checks for Radarr's own search (the next-best path). There the film's year proves nothing: it is put
    into names that carry none ('Future Boy Conan (BDRip ...)[sxales]', the 26-episode show, came back as 'Future Boy
    Conan 1979 [Mirai Shounen Conan] ...' and was grabbed for the 1979 film), so it is taken out first. -> bool"""
    bare = _re.sub(rf"\s*[\[(]?\b{int(m.get('year') or 0)}\b[\])]?", " ", t or "", count=1) if m.get("year") else (t or "")
    return not _RE_SERIES_MARK.search(_re.sub(r"\b(19|20)\d\d\b", " ", bare)) and _film_release_ok(bare, m, own_names)


FILM_FALLBACKS = 10           # next-best searches kept for films: the shows go first and used up all 24 of a run


def hunt_radarr(budget, now, report):
    report["fallback_left"] = max(int(report.get("fallback_left") or 0), FILM_FALLBACKS)
    queued = set()
    try:
        q = http_pool.arr_req("radarr", "GET", "/api/v3/queue?pageSize=1000", timeout=60) or {}
        queued = {int(x["movieId"]) for x in (q.get("records") or []) if x.get("movieId")}
    except Exception:
        pass
    wanted = [(k, m) for k, m in _radarr_wanted() if int(m["id"]) not in queued and _due(f"radarr:movie:{m['id']}", now, missing=k == "missing")]
    wanted.sort(key=lambda km: _last_hunt(f"radarr:movie:{km[1]['id']}"))
    for kind, m in wanted:
        if budget <= 0 or len(report["sent"]) >= MAX_PUSHES:
            break
        key, title, year = f"radarr:movie:{m['id']}", m.get("title") or "", m.get("year")
        label = f"{title} ({year})" + (" (upgrade)" if kind == "cutoff" else "")
        ser = _film_is_a_series(m) if kind == "missing" else None
        if ser:
            _log(key, label, now, None, f"already complete in Sonarr as the series '{ser}'")
            if not (config.HUNT_DRY_RUN or report.get("dry")):   # or Radarr's own feed keeps grabbing it
                http_pool.arr_req("radarr", "PUT", "/api/v3/movie/editor", payload={"movieIds": [int(m["id"])], "monitored": False}, timeout=60)
            continue
        names = _queries([title] + _main_titles(tmdb_id=m.get("tmdbId"), movie=True))
        own_names = [title] + [a.get("title") for a in m.get("alternateTitles") or [] if a.get("title")] + \
                    ([m["originalTitle"]] if m.get("originalTitle") else [])
        results = []
        for qn in names:
            if budget <= 0:
                break
            budget -= 1
            try:
                results += _prowlarr_search(qn, movie=True)
            except Exception as ex:
                report["errors"].append(f"Prowlarr search '{qn}': {str(ex)[:80]}")
        short = _short_title(title)
        if not results and short and budget > 0:
            budget -= 1
            try:
                results += _prowlarr_search(short, movie=True)
                names = names + [short]
            except Exception as ex:
                report["errors"].append(f"Prowlarr search '{short}': {str(ex)[:80]}")
        report["searched"].append(label)
        seadex = _seadex_groups(tmdb_id=m.get("tmdbId"), movie=True)
        cands, seen, failed = [], set(), _sent_and_failed(key)
        for r in results:
            t = r.get("title") or ""
            if not t or t in seen or not (r.get("downloadUrl") or r.get("magnetUrl")):
                continue
            seen.add(t)
            ry = parser.extract_source_year(t)
            if (ry and year and all(abs(int(ry) - y) > 1 for y in audit.movie_years(m))) or t in failed:
                continue
            r["_score"] = _movie_title_ok(t, m, own_names)
            if r["_score"] <= 0 or not _film_release_ok(t, m, own_names):
                continue
            if r.get("protocol") != "usenet" and int(r.get("seeders") or 0) <= 0:
                continue
            cands.append(r)
        # TMDB's other names can also be another cut's ('Death and Rebirth' for 'EVANGELION: DEATH (TRUE)2'): when some
        # releases carry every word of the film's own title, the others are left out
        full = [r for r in cands if _main_words(title) and _main_words(title) <= set(parser.norm_title(_re.sub(r"[._]", " ", r["title"])).split())]
        cands = full or cands
        cands.sort(key=lambda r: (not _re.search(r"\bAV1\b", r["title"], _re.I),) + _rank(r, seadex), reverse=True)   # AV1 only when nothing else
        certain = [r["title"] for r in cands if r.get("_score", 0) >= 0.9 and _certain_film(r["title"], m, own_names, r.get("size"))]
        pushed, why, tries, fallback, refused = None, "nothing found on your indexers", 0, [], []
        for r in cands:
            if tries >= PUSH_TRIES + (4 if fallback and len(fallback) == tries else 0):
                break
            send = None
            tries_t = [r["title"]] + ([_film_clean_title(r["title"], title, year)] if r.get("_score", 0) >= 0.9
                                      and _certain_film(r["title"], m, own_names, r.get("size")) else [])
            for t_try in tries_t:
                try:
                    p = http_pool.arr_req("radarr", "GET", f"/api/v3/parse?title={urllib.parse.quote(t_try)}", timeout=30) or {}
                except Exception:
                    continue
                if int(((p.get("movie") or {}).get("id")) or 0) == int(m["id"]):
                    send = r if t_try == r["title"] else dict(r, title=t_try)
                    break
            if not send:
                continue
            tries += 1
            ok, rej, res = (True, [], {}) if config.HUNT_DRY_RUN else _push("radarr", send, {"tmdbId": m.get("tmdbId"), "imdbId": m.get("imdbId")})
            if ok:
                pushed = arrs.pushed_as(send["title"], r["title"])
                why = "sent to Radarr" + (" (dry run)" if config.HUNT_DRY_RUN else "")
                break
            why = "Radarr rejected: " + "; ".join(rej)[:200]
            refused.append((send, rej, r["title"]))
            fs = _fallback_score(rej, res)
            if fs is not None:
                fallback.append((fs, _rank(r, seadex), send, r, res))
        # out long enough for a better release to have come: by the film's own release dates, as for episodes (a 1991 film
        # added yesterday has nothing to wait for)
        dates = [str(m[k]) for k in ("digitalRelease", "physicalRelease") if m.get(k)] or [f"{int(year or 9998) + 1}"]
        added_old = min(dates) < time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - FALLBACK_AFTER_DAYS * _DAY))
        if (not pushed and kind == "missing" and added_old and report["fallback_left"] > 0 and not config.HUNT_DRY_RUN
                and db.get_setting("hunt_fallback", "true").lower() == "true"
                and not _language_gated("radarr", m.get("qualityProfileId"))):
            report["fallback_left"] -= 1
            try:
                got = _next_best("radarr", f"movieId={m['id']}", lambda r: _radarr_result_fits(r, m, own_names), failed)
            except Exception as ex:
                got, why = None, why + f" | next-best search failed: {str(ex)[:80]}"
            if not got and certain:
                try:
                    t = _film_override(m, certain)
                    got = (t, 0) if t else None
                except Exception as ex:
                    why += f" | override failed: {telemetry.redact(ex)[:80]}"
            if got:
                pushed = got[0]
                why = f"next best: nothing reaches your minimum score; this release scores {got[1]}. Radarr upgrades it when a better one appears"
        if (not pushed and refused and kind == "missing" and added_old and db.get_setting("hunt_fallback", "true").lower() == "true"
                and not _language_gated("radarr", m.get("qualityProfileId"))):
            try:
                pushed = _film_any_version(m, refused)
                why = "any version: nothing reaches your minimum score. Radarr upgrades it when a better one appears" if pushed else why
            except Exception as ex:
                why += f" | any version failed: {telemetry.redact(ex)[:80]}"
        if cands and not tries and not pushed:
            why = f"{len(cands)} release(s) found, but Radarr maps none of them to this movie"
        if config.HUNT_DRY_RUN and not pushed:
            report.setdefault("audit", []).append({
                "item": label, "why": why, "queries": names, "results": len(results), "covering": len(cands),
                "sample": [r.get("title") for r in results][:8]})
        _log(key, label, now, pushed, why)
        (report["sent"] if pushed else report["missed"]).append(f"{label}: {pushed or why}")
    return budget


def run(force=False):
    """One hunting run. -> (ok, message)"""
    if not config.PROWLARR_URL or not config.PROWLARR_KEY:
        return False, "Release Hunter needs PROWLARR_URL and PROWLARR_API_KEY"
    _ensure_table()
    now = int(time.time())
    last = int(db.get_setting("hunt_last_run", "0") or 0)
    if not force and now - last < MIN_HOURS_BETWEEN_RUNS * 3600:
        return True, f"Release Hunter ran {int((now - last) / 3600)} h ago; next run after {MIN_HOURS_BETWEEN_RUNS} h"
    db.set_setting("hunt_last_run", str(now))
    budget = int(db.get_setting("hunt_budget", str(SEARCH_BUDGET)) or SEARCH_BUDGET)
    report = {"searched": [], "sent": [], "missed": [], "errors": [], "fallback_left": FALLBACK_SEARCHES}
    sonarr, radarr = bool(config.ANIME_SONARR_URL), bool(config.ANIME_RADARR_URL)
    movies = min(budget, max(1, int(budget * MOVIE_SHARE))) if radarr else 0
    left = {"searches": movies}   # for films: their share, and what the shows didn't use

    def on_disk():
        from . import adopt
        found = [(t, r["episodes"]) for t, r in adopt.adopt_strays() + adopt.fill_from_packs() if r["episodes"]]
        if found:
            report["on_disk"] = [f"{t}: {n} file(s)" for t, n in found]
            time.sleep(30)   # Sonarr moves them in; nothing it just got is searched for

    def links():
        from . import speclinks
        report["linked_specials"] = sum(map(len, speclinks.run(now).values()))

    def owned():
        report["owned_specials"] = len(ova.mark_owned(now))

    def freeleech():
        from . import freeleech as fl
        report["freeleech"] = fl.run(now)

    def shows():
        left["searches"] = max(0, hunt_sonarr(budget - movies, now, report)) + movies

    def films():
        if left["searches"] > 0:
            hunt_radarr(left["searches"], now, report)

    def seadex():
        from . import seadex_upgrade
        sx = seadex_upgrade.run()
        report["seadex"] = {k: v for k, v in sx.items() if k != "items"}
        report["sent"] += [f"SeaDex upgrade: {i['release']} ({i['name']})" for i in sx["items"] if i["status"] in ("pushed", "would_push")]

    report["seconds"] = {}
    broke = []
    for name, doing, wanted, step in (
            ("Files already on disk", "missing episodes that are already in your folders", sonarr, on_disk),
            ("Entries of specials", "the AniDB entries of missing specials", sonarr and not config.HUNT_DRY_RUN, links),
            ("Specials you already have", "missing specials you already have", sonarr and not config.HUNT_DRY_RUN, owned),
            ("Freeleech", "asking trackers that are freeleech now", sonarr and not config.HUNT_DRY_RUN, freeleech),
            ("Sonarr", "looking for missing episodes", sonarr, shows),
            ("Any version", "any version for missing seasons nothing in your profile fills", sonarr, lambda: fill_missing(now, report)),
            ("Specials under their own names", "specials under their own names", sonarr, lambda: ova.fill(now, report)),
            ("Direct search", "episodes only Prowlarr finds", sonarr, lambda: direct_fill(now, report)),
            ("Radarr", "looking for missing movies", radarr, films),
            ("SeaDex", "comparing the library with SeaDex's best releases", db.get_setting("seadex_auto", "true").lower() == "true", seadex)):
        if not wanted:
            continue
        config.set_state(progress=f"Release Hunter: {doing}...")
        t = time.time()
        try:   # each on its own: one that fails doesn't stop the others
            step()
        except Exception as ex:
            report["errors"].append(f"{name}: {str(ex)[:120]}")
            broke.append(name)
        report["seconds"][name] = round(time.time() - t)
    msg = (f"Release Hunter: searched {len(report['searched'])} show(s)/movie(s), sent {len(report['sent'])} release(s)"
           + _trouble(report["errors"], broke))
    config.diag_log("HUNT", msg + (" | sent: " + " | ".join(report["sent"][:10]) if report["sent"] else ""))
    # trimmed list by list, so the stored report stays valid JSON however big a run is
    keep = {k: v for k, v in report.items() if k not in ("audit", "fallback_left")}
    for k in ("missed", "searched", "sent"):
        if isinstance(keep.get(k), list) and len(json.dumps(keep, ensure_ascii=False)) > 20000:
            keep[k] = [str(x)[:200] for x in keep[k][:60]] + ([f"... {len(keep[k]) - 60} more"] if len(keep[k]) > 60 else [])
    db.set_setting("hunt_last_report", json.dumps(keep, ensure_ascii=False)[:60000])
    if report.get("audit"):
        try:
            with open("/tmp/hunt_audit.json", "w") as fh:
                json.dump(report["audit"], fh, ensure_ascii=False)
        except OSError:
            pass
    # one release an indexer didn't hand over is no failed run: 56 were sent, and the page said FAILED
    return not broke and not (report["errors"] and not report["sent"]), msg


def _trouble(errors, broke):
    """What went wrong in a run, in words: the steps that broke off, else the first search or download that failed."""
    from . import telemetry
    if broke:
        return ", broke off: " + ", ".join(broke)
    if not errors:
        return ""
    first = str(errors[0])
    why = "the indexer didn't hand over the release" if "HTTP 409" in first and "grab failed" in first else telemetry.redact(first.split(": ", 1)[-1])[:80]
    return f", {len(errors)} didn't work and is tried again: {first.split(': ')[0][:60] if why.startswith('the indexer') else first.split(':')[0][:60]} ({why})"


def recent(limit=50):
    _ensure_table()
    with db.db_conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM hunt_log ORDER BY last_hunt DESC LIMIT ?", (int(limit),))]


# ------------------------------------------------------------------------------------------------ imports
# opening/ending videos, previews, menus, commercials: never an episode or a special
_RE_EXTRA_FILE = _re.compile(r"(?:\bNC(?:OP|ED)\d*[a-z]?\b|(?<![A-Za-z0-9])(?:OP|ED)\s?\d{1,2}[a-z]?(?![A-Za-z0-9])|"
                            r"(?i:\bcreditless\b|\bclean\s(?:opening|ending)\b|\bpreview\b|\byokoku\b|\bmenu\b|\btrailer\b|"
                            r"\bteaser\b|\b(?:nc)?(?:op|ed|opening|ending|cm|pv)s?\s(?:&\s(?:ed|endings?)\s)?collection\b)|\bPV\s?\d*\b|\bCM\s?\d+\b|\bBD\s?Box\s(?:CM|PV)\b)")
_VIDEO = (".mkv", ".mp4", ".avi", ".m2ts", ".ts", ".webm", ".mov", ".wmv", ".ogm")


def _stem_tokens(text):
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in audit._title_tokens(text)}


_RE_FILM_WORDS = _re.compile(r"(?i)\b(?:movie|film|gekijou?ban|theatrical|the\s+movie)\b")


def _verify_special(series_id, ep_id, rel_title):
    """-> the special (S00) episode id a film/OVA-named release really is: Sonarr's pick when the release names it and
    names no other special as well, another special when that one is clearly named instead; None when unclear."""
    series = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(series_id)}", timeout=30) or {}
    show = series.get("title") or ""
    try:
        # 'Momentary Lily - 14' for S00E01 when S01 has 13 episodes: episode N+k of the season is special k
        sp = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(ep_id)}", timeout=30) or {}
        if int(sp.get("seasonNumber") or 1) == 0 and audit.continuation_special(
                rel_title, [{"season": 0, "episode": sp.get("episodeNumber")}], series_id):
            return int(ep_id)
    except Exception:
        pass
    rel = _stem_tokens(_re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel_title))
    if _RE_REGULAR_EP.search(rel_title):
        return None
    if _RE_FILM_WORDS.search(rel_title):
        # '[Koten_Gars] Burn the Witch {Movie Version}' for S00E02 'Burn the Witch' (63 min): a release naming a film
        # cut is the show's only film-length special, even when that special carries nothing but the show's name
        sps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or []
        films = [e for e in sps if int(e.get("runtime") or 0) >= FILM_MIN_MINUTES]
        if len(films) == 1 and int(films[0]["id"]) == int(ep_id):
            return int(ep_id)
    scores = {}
    for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or []:
        words = _stem_tokens(e.get("title") or "") - _stem_tokens(show)
        if words:
            scores[int(e["id"])] = (len(words & rel) / len(words), len(words & rel))
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if not ranked or ranked[0][1][1] == 0:
        # a special with a generic title ('OVA', 'OAD', 'Special') that the release names ('Big Order S01+OVA'), the
        # only special of the show with that title
        if ep_id:
            sp = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or []]
            me = next((e for e in sp if int(e["id"]) == int(ep_id)), None)
            gen = parser.norm_title(me.get("title") or "") if me else ""
            if gen in ("ova", "oad", "ona", "special", "sp") and sum(1 for e in sp if parser.norm_title(e.get("title") or "") == gen) == 1 \
                    and _re.search(rf"(?i)(?:\b|S\d{{1,2}}\+?)({gen})\b", rel_title):
                return ep_id
        # a special whose title is the show's name plus a letter ('Gantz:O'): the release names it as a whole
        rel_n = f" {parser.norm_title(_re.sub(r'[._]', ' ', rel_title))} "
        for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or []:
            t = parser.norm_title(_re.sub(r"[:._]", " ", e.get("title") or ""))
            if int(e["id"]) == int(ep_id) and len(t) >= 5 and t != parser.norm_title(show) and f" {t} " in rel_n:
                return ep_id
        return None
    best, (ratio, hits) = ranked[0]
    if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
        # specials named alike but numbered ('Hi-Evolution 1' / '2: Anemone' / '3'): the release's number decides
        tied = [k for k, v in ranked if v == ranked[0][1]]
        titles = {int(e["id"]): e.get("title") or "" for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or []}
        rel_n = _small_numbers(rel_title)
        fit = [k for k in tied if _small_numbers(titles.get(k, "")) and _small_numbers(titles.get(k, "")) <= rel_n]
        if len(fit) != 1:
            return None   # two specials named equally
        best = fit[0]
        if best == ep_id:
            return ep_id
        return best if ratio >= 0.75 else None
    if best == ep_id and ratio >= 0.5:
        return ep_id
    return best if ratio >= 0.75 and hits >= 2 else None


def _ep_has_file(episode_id):
    try:
        return bool((http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(episode_id)}", timeout=20) or {}).get("hasFile"))
    except Exception:
        return False


def _grab_records(download_id):
    """Every regular episode Sonarr's 'grabbed' history records name for a download. -> [{seriesId, episodeId, episode}]"""
    h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(download_id)}&eventType=1&includeEpisode=true&pageSize=500",
                          timeout=30) or {}
    out, seen = [], set()
    for r in (h.get("records") if isinstance(h, dict) else h) or []:
        ep = r.get("episode") or {}
        if r.get("episodeId") and r.get("seriesId") and int(ep.get("seasonNumber") or 0) > 0 and int(r["episodeId"]) not in seen:
            seen.add(int(r["episodeId"]))
            out.append({"seriesId": int(r["seriesId"]), "episodeId": int(r["episodeId"]), "episode": ep})
    return out


def _grab_record(download_id):
    """Sonarr's 'grabbed' history record for a download: {seriesId, episodeId, episode} or None."""
    h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(download_id)}&eventType=1&includeEpisode=true&pageSize=20",
                          timeout=30) or {}
    recs = [r for r in (h.get("records") if isinstance(h, dict) else h) or [] if r.get("episodeId") and r.get("seriesId")]
    if len({int(r["episodeId"]) for r in recs}) != 1:
        return None
    return {"seriesId": int(recs[0]["seriesId"]), "episodeId": int(recs[0]["episodeId"]), "episode": recs[0].get("episode") or {},
            "quality": recs[0].get("quality"), "languages": recs[0].get("languages") or []}


LOST_IMPORT_HOURS = 6         # 'importing' this long with no series: the import finished (or never will), Sonarr lost track


def _numbered_after_title(paths, titles, episodes):
    """A pack of a show whose own name ends in a number ('Golgo 13 - 05'): Sonarr reads that number as the episode in
    every file. The number after the name is the episode. Only for a one-season show, when every file has its own
    number and every number is an episode of it. -> [(path, episode)] for the episodes without a file, or []"""
    names = sorted({parser.norm_title(t) for t in titles if t and _re.search(r"\d\s*$", t)}, key=len, reverse=True)
    regular = [e for e in episodes if int(e.get("seasonNumber") or 0) > 0]
    if not names or len(paths) < 3 or len({e["seasonNumber"] for e in regular}) != 1:
        return []
    by_no, out = {int(e["episodeNumber"]): e for e in regular}, {}
    for p in paths:
        stem = parser.norm_title(_re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", os.path.splitext(os.path.basename(str(p)))[0]))
        m = next((m for m in (_re.match(_re.escape(n) + r"\s+(?:ep(?:isode)?\s*)?(\d{1,3})(?:v\d)?(?=\s|$)", stem) for n in names) if m), None)
        if not m or int(m.group(1)) not in by_no or int(m.group(1)) in out:
            return []
        out[int(m.group(1))] = p
    return [(p, by_no[n]) for n, p in sorted(out.items()) if not by_no[n].get("hasFile")]


def _name_lost_rows(rows):
    """Queue rows Sonarr no longer ties to a series: its grab records still say which episodes (specials too) the
    download was for. One row per episode, or the rows as they were when that isn't known. -> rows"""
    if not rows or rows[0].get("seriesId") or not rows[0].get("downloadId"):
        return rows
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(rows[0]['downloadId']))}&eventType=1"
                              "&includeEpisode=true&pageSize=500", timeout=30) or {}
    except Exception:
        return rows
    recs = {int(r["episodeId"]): r for r in (h.get("records") if isinstance(h, dict) else h) or [] if r.get("episodeId") and r.get("seriesId")}
    if not recs or len({int(r["seriesId"]) for r in recs.values()}) != 1:
        return rows
    return [dict(rows[0], seriesId=int(r["seriesId"]), episodeId=i, episode=r.get("episode") or {}, _lost=True) for i, r in recs.items()]


def _remove_queue(rec, blocklist, why):
    """Take a download that can never be imported out of Sonarr's queue and delete its data from the download client
    (it never reached the library). Blocklisted when Sonarr would otherwise grab the same release again."""
    try:
        keep = config.seed_protected(rec.get("indexer"))
        http_pool.arr_req("sonarr", "DELETE", f"/api/v3/queue/{int(rec['id'])}?removeFromClient={'false' if keep else 'true'}"
                          f"&blocklist={'true' if blocklist else 'false'}",
                          timeout=60)
        config.diag_log("QUEUE_CLEAN", f"Removed '{rec.get('title')}' from Sonarr's queue ({why})" + (", blocklisted" if blocklist else "")
                        + (f"; still seeding ({rec.get('indexer')} has a minimum seeding time)" if keep else ""))
        return True
    except Exception as ex:
        print(f"[WARN] Queue clean: could not remove {rec.get('title')}: {ex}")
        return False


def _special_file_from_same_release(ep, rec):
    """The special's current file came from this very release (same release group and quality): a re-grab adds
    nothing. Covers imports logged under the file's name ('S01OVA') instead of the release's."""
    try:
        ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ep['episodeFileId'])}", timeout=30) or {}
    except Exception:
        return False
    # Sonarr's history: an earlier grab of this exact release name, imported for this episode afterwards
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?episodeId={int(ep['id'])}&pageSize=30", timeout=30) or {}
        recs = sorted((h.get("records") if isinstance(h, dict) else h) or [], key=lambda r: str(r.get("date") or ""))
        want, seen_grab = parser.norm_title(rec.get("title") or ""), False
        for r in recs:
            if r.get("eventType") == "grabbed" and parser.norm_title(r.get("sourceTitle") or "") == want \
                    and str((r.get("data") or {}).get("downloadId") or r.get("downloadId") or "") != str(rec.get("downloadId") or ""):
                seen_grab = True
            elif seen_grab and r.get("eventType") in ("downloadFolderImported", "episodeFileImported"):
                return True
    except Exception:
        pass
    grp = str(ef.get("releaseGroup") or "").strip().lower()
    m = _re.search(r"-([A-Za-z0-9]+)\s*$", str(rec.get("title") or "")) or _re.search(r"^\[([^\]]+)\]", str(rec.get("title") or ""))
    rel_grp = (m.group(1) if m else "").lower()
    q_have = (((ef.get("quality") or {}).get("quality") or {}).get("name") or "").lower()
    q_new = (((rec.get("quality") or {}).get("quality") or {}).get("name") or "").lower()
    return bool(grp and rel_grp and grp == rel_grp and q_have and q_have == q_new)


def _same_release_imported(rec):
    """This download is another copy of something Sonarr already imported in the last 3 days: its release name, or
    every one of its video files' names, is in the series' import history. -> bool"""
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={int(rec['seriesId'])}&eventType=3", timeout=30) or []
    except Exception:
        return False
    h = h.get("records", []) if isinstance(h, dict) else h
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 3 * _DAY))
    done = {parser.norm_title(os.path.splitext(str(x.get("sourceTitle") or ""))[0]) for x in h if str(x.get("date") or "") >= cutoff}
    if parser.norm_title(rec.get("title") or "") in done:
        return True
    try:
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(str(rec.get('downloadId')))}"
                                  f"&seriesId={int(rec['seriesId'])}&filterExistingFiles=false", timeout=60) or []
    except Exception:
        return False
    names = [parser.norm_title(os.path.splitext(os.path.basename(str(i.get("path") or "")))[0]) for i in items
             if str(i.get("path") or "").lower().endswith(_VIDEO)]
    return bool(names) and all(n in done for n in names)


STALE_BLOCKED_HOURS = 12   # it was 48: spare copies filled the Arr Guard's list for two days


def _imported_from(download_id):
    """Sonarr's history has an import from this download. -> bool"""
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(download_id))}&pageSize=50", timeout=30) or {}
    except Exception:
        return False
    h = h.get("records", []) if isinstance(h, dict) else h
    return any(x.get("eventType") in ("downloadFolderImported", "episodeFileImported") for x in h)


def _all_have_files(rows):
    """Every episode these queue rows are for has a file now (read fresh: the queue's own copies go stale). -> bool"""
    ids = {int((r.get("episode") or {}).get("id") or r.get("episodeId") or 0) for r in rows} - {0}
    if not ids:
        return False
    try:
        eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(rows[0]['seriesId'])}", timeout=60) or []
    except Exception:
        return False
    have = {int(e["id"]) for e in eps if e.get("hasFile")}
    return ids <= have


def _all_files_used(download_id, left):
    """Every video in this download was imported from it already, so it holds nothing for the episodes still missing:
    Hozuki's 'OAD Season 1' was sent for S00E01-07 and has four files, so it sat blocked for the other three. -> bool"""
    vids = {os.path.basename(str(i.get("path") or "")).lower() for i in left or [] if str(i.get("path") or "").lower().endswith(_VIDEO)}
    if not vids:
        return False
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(download_id))}&pageSize=500", timeout=30) or {}
    except Exception:
        return False
    h = h.get("records", []) if isinstance(h, dict) else h
    done = {os.path.basename(str((x.get("data") or {}).get("droppedPath") or "")).lower() for x in h if x.get("eventType") == "downloadFolderImported"}
    return vids <= done


def _untrack(rec, why, blocklist=False):
    """Sonarr stops tracking a finished download; the client keeps it. Blocklisted only when asked (a pack that turned
    out to lack the episodes it was sent for must not be sent for them again). -> 1 or 0"""
    try:
        http_pool.arr_req("sonarr", "DELETE", f"/api/v3/queue/{int(rec['id'])}?removeFromClient=false"
                          + ("&blocklist=true&skipRedownload=true" if blocklist else "&blocklist=false"), timeout=60)
        config.diag_log("QUEUE_CLEAN", f"Sonarr stopped tracking '{rec.get('title')}' ({why}); the download client keeps it")
        return 1
    except Exception as ex:
        print(f"[WARN] Queue clean: could not untrack {rec.get('title')}: {ex}")
        return 0


def clean_stale_blocked():
    """A download blocked at import for 2+ days whose episodes all already have files can't add anything: Sonarr refused
    it as no upgrade, or matched it to the wrong episode ('Part 2 - 10' read as 1x10). It is removed and blocklisted.
    Downloads for episodes still missing are left alone (the import fix or you may still place them). -> removed"""
    if not config.ANIME_SONARR_URL:
        return 0
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000&includeEpisode=true&includeUnknownSeriesItems=true", timeout=90) or {}
    by_dl = {}
    for x in q.get("records") or []:
        by_dl.setdefault(x.get("downloadId") or x["id"], []).append(x)
    now, removed = time.time(), 0
    for dl, rows in by_dl.items():
        if not rows[0].get("seriesId") and str(rows[0].get("status") or "").lower() == "completed" \
                and rows[0].get("trackedDownloadState") in ("importing", "importBlocked", "importPending") and _age_hours(rows[0]) >= LOST_IMPORT_HOURS:
            # placed by hand or by us, file by file: Sonarr leaves the entry at 'importing' for good and without a
            # series, so nothing that reads the queue saw it (five Kinnikuman files, Yamato season 1: two days)
            named = _name_lost_rows(rows)
            if named[0].get("_lost") and _all_have_files(named):
                why = "Sonarr lost track of it and every episode it was grabbed for has a file"
                if str(rows[0].get("protocol") or "").lower() == "torrent":
                    # Sonarr answers 200 to a plain 'stop tracking' and then keeps a download with no series ('unable to
                    # ignore download for unknown series'); marking it blocklisted does end it, and nothing is searched
                    removed += _untrack(rows[0], why, blocklist=True)
                else:
                    removed += _remove_queue(rows[0], blocklist=False, why=why)
                continue
        nothing = all(r.get("trackedDownloadState") == "importPending" and "no files found are eligible" in
                      " ".join(m for st in r.get("statusMessages") or [] for m in st.get("messages") or []).lower() for r in rows)
        if not nothing and any(r.get("trackedDownloadState") != "importBlocked" for r in rows):
            continue
        if not rows[0].get("seriesId") and isinstance(dl, str):
            g = _grab_record(dl)   # a download Sonarr can't name ('unable to parse'): its grab record knows the series
            if g:
                rows = [dict(r, seriesId=g["seriesId"]) for r in rows]
        if rows[0].get("seriesId") and isinstance(dl, str):
            try:
                left = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={int(rows[0]['seriesId'])}"
                                         "&filterExistingFiles=false", timeout=60) or []
            except Exception:
                left = None
            if left == []:
                # its files are gone (imported one by one, then cleaned up by the client): a dead queue entry
                removed += _remove_queue(rows[0], blocklist=False, why="no files left in the download to import")
                continue
        if rows[0].get("seriesId") and isinstance(dl, str) and str(rows[0].get("status") or "").lower() == "completed" \
                and _imported_from(dl) and _all_have_files(rows):
            # its files are in the library already, yet Sonarr keeps it and imports it over and over (Getter Robo's
            # pack: 200+ imports for 51 files), or into slots a remap emptied. Sonarr stops tracking it; the client
            # keeps it (it's the source of those files, maybe still seeding), nothing is blocklisted.
            removed += _untrack(rows[0], "its files are already imported and every episode has a file")
            continue
        if rows[0].get("seriesId") and isinstance(dl, str) and str(rows[0].get("status") or "").lower() == "completed" \
                and _all_files_used(dl, left):
            removed += _untrack(rows[0], "every file in it is imported; it doesn't have the other episodes it was sent for", blocklist=True)
            continue
        eps = [r.get("episode") for r in rows]
        if eps and all(e and e.get("hasFile") for e in eps) and rows[0].get("seriesId") and _same_release_imported(rows[0]):
            # a second download of a release whose files Sonarr already imported (parallel searches grabbed it twice)
            removed += _remove_queue(rows[0], blocklist=False, why="the same release was already imported from another download")
            continue
        try:
            added = _utc(rows[0].get("added"))
        except Exception:
            continue
        msgs = "; ".join(m for r in rows for st in r.get("statusMessages") or [] for m in st.get("messages") or [])
        refused = bool(_re.search(r"not an? (?:custom format )?upgrade", msgs, _re.I))   # Sonarr itself said it adds nothing
        if now - added < STALE_BLOCKED_HOURS * 3600 or not eps or not (refused or all(e and e.get("hasFile") for e in eps)):
            continue
        msgs = msgs[:160]
        removed += _remove_queue(rows[0], blocklist=True, why=f"blocked {int((now - added) / 3600)} h, every episode already has a file: {msgs}")
    return removed


_RE_EP_TITLE = _re.compile(r"\bS\d{1,2}E\d{1,4}\b[\s._-]+(.+)$", _re.I)
_RE_TECH = _re.compile(r"(?i)\b(?:\d{3,4}p|web[\s._-]?(?:dl|rip)|blu[\s._-]?ray|bd(?:rip)?|remux|hevc|avc|[xh][\s._]?26[45]|aac|ddp?|flac|opus|"
                       r"dual|audio|multi|subs?|cr|nf|amzn|dsnp|hmax|vrv|repack|proper|10[\s._-]?bit)\b.*$")


def _season_overview(ser):
    """'S1 2012 Messenger of Iscandar; S2 2017 AD 2202...; S4 2024 Fire the Starting Gun...' for the model."""
    sid = int(ser.get("id") or 0)
    if "_seasons" not in ser:
        try:
            E = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=30) or []
        except Exception:
            E = []
        first = {}
        for e in sorted(E, key=lambda e: (e["seasonNumber"], e["episodeNumber"])):
            first.setdefault(e["seasonNumber"], e)
        ser["_seasons"] = "; ".join(f"S{n} {str(e.get('airDate') or '?')[:4]} '{(e.get('title') or '')[:45]}'" for n, e in sorted(first.items()) if n > 0)[:900]
    return ser["_seasons"]


def _release_is_series(rec, cache):
    """For a download Sonarr matched only through its grab history: does the release's own name say this show?
    'same' when every word of the show name it carries is in the series' titles (and an episode title it carries
    shares a word with the episode's), 'other' when it carries words no title of the series has ('Getter Robo Arc'
    for Getter Robo: another show or a sequel), '' when unsure."""
    sid = int(rec.get("seriesId") or 0)
    if sid not in cache:
        try:
            cache[sid] = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
        except Exception:
            cache[sid] = {}
    ser = cache[sid]
    if not ser:
        return ""
    # a Usenet post named '<pack> [1+9] - <file name>': the file name says which show and episode it is, the front half
    # hides it from Sonarr (13 finished episodes of Four Knights of the Apocalypse waited for a hand)
    rel = _re.sub(r"^.*\[\d{1,4}\+\d{1,4}\]\s*-\s*(?=\S{6})", "", rec.get("title") or "")
    own, sn = _own_title_season(rel, ser), (rec.get("episode") or {}).get("seasonNumber")
    if own and sn in (None, own):
        return "same"   # the season's own title ('Scramble for the Throne'): the model called it another show and two finished packs were thrown away
    try:
        p = http_pool.arr_req("sonarr", "GET", f"/api/v3/parse?title={urllib.parse.quote(rel)}", timeout=30) or {}
    except Exception:
        return ""
    if int((p.get("series") or {}).get("id") or 0) == sid:
        return "same"
    shown = (p.get("parsedEpisodeInfo") or {}).get("seriesTitle") or ""
    # Sonarr leaves technical tags in a show name it half-read ('Macross II (BDRip 1440x  HEVC FLACx2 2'): the name
    # ends at the first bracket
    shown = _re.split(r"\s*[\[(]", shown)[0].strip()
    if not shown:
        # Sonarr can't read a name with no episode numbers ('Macross II (BDRip 1440x1080p x265 ...)[sxales](v2)'):
        # the show name is what our own parser takes from it
        shown = parser.parse_anime_filename(rel).get("title") or ""
    names = [ser.get("title") or "", ser.get("sortTitle") or ""] + [a.get("title") or "" for a in ser.get("alternateTitles") or []]
    if "_anidb" not in ser:
        ser["_anidb"] = _main_titles(tvdb_id=ser.get("tvdbId"))
        # the offline anime database's synonyms too: 'Youkoso Japari Park' is 'Welcome to Japari Park', and Sonarr
        # had no alternate titles for it while the AniDB title lookup came back empty
        try:
            from . import animedb
            for h in animedb.lookup_title(ser.get("title") or "")[:3]:
                full = animedb.by_id(anidb_id=h.get("anidb_id"), mal_id=h.get("mal_id"), anilist_id=h.get("anilist_id")) or {}
                ser["_anidb"] += [h.get("title") or ""] + list(full.get("synonyms") or [])
        except Exception:
            pass
    names += ser["_anidb"]
    known = set().union(*[_stem_tokens(n) for n in names if n])
    words = {w for w in _stem_tokens(shown) if not w.isdigit()}
    if not words:
        return ""
    # spelling variants ('Bungou' / 'Bungo') are the same word
    extra = {w for w in words - known if not any(difflib.SequenceMatcher(None, w, k).ratio() >= 0.8 for k in known)}
    if extra:
        # extra words can be another show ('Getter Robo Arc'), a later season TVDB files under this show ('Rebel 3199'
        # is Star Blazers 2199 S4), or an uploader's tag ('meow meow - Kokoro Connect'): the model decides, with the
        # show's seasons in front of it; no verdict (GPU busy, unsure) leaves the download alone
        ep = rec.get("episode") or {}
        try:
            eps = [{"season": ep.get("seasonNumber"), "episode": ep.get("episodeNumber"), "title": ep.get("title")}] if ep else None
            sev, why = llm_agent.verify_suspicious_queue_grab("sonarr", rel, ser.get("title") or "", target_year=ser.get("year"),
                                                              tlbl=f"S{int(ep.get('seasonNumber') or 0):02d}E{int(ep.get('episodeNumber') or 0):02d}",
                                                              episodes=eps, seasons=_season_overview(ser), wait=False)
        except Exception:
            sev = ""
        return "other" if sev else ""
    if words - known:
        return ""
    m = _RE_EP_TITLE.search(_re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel))
    ep_words = _stem_tokens(_RE_TECH.sub("", m.group(1))) if m else set()
    if len(ep_words) >= 2:
        ep = rec.get("episode") or {}
        if not (ep_words & _stem_tokens(ep.get("title") or "")):
            return ""   # names an episode title that isn't this episode's: another adaptation, left for review
    return "same"


_RE_FILE_EPNUM = _re.compile(r"(?i)(?:\bS\d{1,2})?(?:\bE|\bEp\.?\s?|\s-\s)(\d{1,3})(?:v\d)?(?=\s|[\[(._-]|$)")


_RE_JP_NO = _re.compile(r"\u7b2c\s*0*(\d{1,3})\s*[\u8a71\u56de]")


def _file_numbers(name):
    """The episode numbers in a file name; '\u7b2c136\u8a71' is Japanese for episode 136 (Kinnikuman's pack, 87-137). -> set"""
    name = str(name or "").replace("_", " ")   # '[Exiled-Destiny]_Midori_Days_Ep03v2_(1F46E8D6)'
    jp = {int(m.group(1)) for m in _RE_JP_NO.finditer(name)}
    return jp or {int(m.group(1)) for m in _RE_FILE_EPNUM.finditer(name)}


def _without_bonus(vids, eps):
    """'Tenchi in Tokyo' had all 26 episodes and ten small extras Sonarr couldn't read ('SP4', '[CM]', '[ON AIR Materials]'), and
    for those nothing went in. When the files that were read hold every episode it was grabbed for, once each, the unread ones hold
    none of them. -> [file]"""
    read = [int(e["id"]) for v in vids for e in v.get("episodes") or [] if e.get("id")]
    return [v for v in vids if v.get("episodes")] if eps and set(eps) <= set(read) and len(read) == len(set(read)) else vids


def _number_unread_files(vids, eps):
    """A sequel's pack named by its own title ('Space Battleship Yamato 2205 E05') was grabbed for one season of the
    show TVDB files it under (Star Blazers 2199 S3), and Sonarr can't read the files ('Invalid season or episode').
    When every video file is unread, each names one episode number, the numbers are distinct, and each is an episode
    of that one season the download was grabbed for, file 'E05' is that season's episode 5. Fills in the files'
    'episodes' as Sonarr's own reading would. -> None"""
    if not vids or any(v.get("episodes") for v in vids):
        return
    seasons = {int(e.get("seasonNumber") or 0) for e in eps.values()}
    if len(seasons) != 1 or 0 in seasons:
        return
    by_no = {int(e.get("episodeNumber") or 0): (i, e) for i, e in eps.items()}
    nums = []
    for v in vids:
        name = os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]
        name = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)
        found = _file_numbers(name)
        if len(found) != 1:
            return
        nums.append(found.pop())
    if len(set(nums)) != len(nums) or not all(n in by_no for n in nums):
        return
    for v, n in zip(vids, nums):
        i, e = by_no[n]
        v["episodes"] = [{"id": i, "seasonNumber": e.get("seasonNumber"), "episodeNumber": n, "hasFile": e.get("hasFile"), "monitored": e.get("monitored", True)}]


_RE_BARE_NO = _re.compile(r"^\s*(?:Episode|Ep|E)?[\s._#-]*(\d{1,3})(?:v\d)?\s*$", _re.I)


def _names_show_and_season(rel, names, sn):
    """The release carries a whole title of the show (4+ words, one typo allowed: 'Gina' for 'Ginga Eiyuu Densetsu -
    Die Neue These') and says it is this very season ('- Seiran (Season 2)'). The leftover word is then the season's
    own subtitle. -> bool"""
    tags = {int(a or b) for a, b in _re.findall(r"\bSeason\s*(\d{1,2})\b|\bS(\d{1,2})\b", rel or "", _re.I)}
    if tags != {int(sn or 0)}:
        return False
    have = _stem_tokens(rel)
    for n in names:
        want = {w for w in _stem_tokens(_re.sub(r"\(\d{4}\)", " ", n or "")) if not w.isdigit()}
        gone = want - have
        if len(want) >= 4 and (not gone or (len(gone) == 1 and max((difflib.SequenceMatcher(None, next(iter(gone)), h).ratio() for h in have), default=0) >= 0.85)):
            return True
    return False


def _number_bare_season(vids, eps):
    """A season pack whose files are only numbered ('Episode 1.mkv' ... 'Episode 12.mkv', Die Neue These: Seiran):
    Sonarr reads 'Episode 4' as the whole season and 'Episode 12' as season 1. When the download was grabbed for one
    whole season and the files are exactly that season's episode numbers, one each, the number is the episode; this
    replaces Sonarr's reading. Any other file, a gap or a different count leaves everything as it was. -> bool"""
    seasons = {int(e.get("seasonNumber") or 0) for e in eps.values()}
    if len(vids) < 3 or len(seasons) != 1 or 0 in seasons:
        return False
    by_no = {int(e.get("episodeNumber") or 0): (i, e) for i, e in eps.items()}
    nums = []
    for v in vids:
        m = _RE_BARE_NO.match(os.path.splitext(os.path.basename(str(v.get("path") or "")))[0])
        if not m:
            return False
        nums.append(int(m.group(1)))
    if sorted(nums) != list(range(1, len(eps) + 1)) or set(nums) != set(by_no):
        return False
    for v, n in zip(vids, nums):
        i, e = by_no[n]
        v["episodes"] = [{"id": i, "seasonNumber": e.get("seasonNumber"), "episodeNumber": n, "hasFile": e.get("hasFile"),
                          "monitored": e.get("monitored", True)}]
    return True


_RE_LEAD_NO = _re.compile(r"^\s*(?:E|EP|Episode\s*)?(\d{1,3})(\.\d)?\s*[-._ ]+\s*(\S.*)$", _re.I)


def _number_by_title(vids, series_id, eps):
    """A pack whose files are named '01 Ryoko Resurrected' ... '13 Here Comes Jurai' (Tenchi Muyo! Ryo-Ohki, seasons
    1 and 2 in one download): Sonarr reads every file as the whole season ('Single episode file contains all
    episodes'). Each file goes to the one episode of the show whose title is the file's title AND whose episode or
    absolute number is its leading number; a '07.5' file is a special between episodes and is left out. Episodes of
    another season in the same pack are added when empty and monitored. Only when Sonarr reads no file as a single
    episode, and every file resolves. -> the files to import (vids unchanged when this doesn't apply)"""
    if not vids or any(len(v.get("episodes") or []) == 1 for v in vids):
        return vids
    allep = config.ttl_cached(f"sonarr_eps:{int(series_id)}", 600,
                              lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=60) or [])
    regular = [e for e in allep if int(e.get("seasonNumber") or 0) > 0]
    mapped = []
    for v in vids:
        name = os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]
        name = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name).strip()
        m = _RE_LEAD_NO.match(name)
        if not m:
            return vids
        if m.group(2):
            continue   # '07.5 Mihoshi's Space Adventure': a special between episodes
        n, t = int(m.group(1)), m.group(3)
        hits = [e for e in regular if parser.titles_genuinely_match(t, e.get("title") or "")
                and n in (e.get("absoluteEpisodeNumber"), e.get("episodeNumber"))]
        if len(hits) != 1:
            return vids
        mapped.append((v, hits[0]))
    if not mapped or len({int(e["id"]) for _, e in mapped}) != len(mapped):
        return vids
    for v, e in mapped:
        v["episodes"] = [{"id": int(e["id"]), "seasonNumber": e.get("seasonNumber"), "episodeNumber": e.get("episodeNumber"),
                          "hasFile": e.get("hasFile"), "monitored": e.get("monitored", True)}]
        if not e.get("hasFile") and e.get("monitored", True):
            eps.setdefault(int(e["id"]), e)
    return [v for v, _ in mapped]


def _number_some_unread(vids, eps):
    """Sonarr read most of a pack but not every file ('Macross II - 01v2 (BDRip 1440x1080p ...)'): an unread file that
    names exactly one episode number, of the one season the download was grabbed for, still empty and not read by
    another file, is that episode. -> None"""
    seasons = {int(e.get("seasonNumber") or 0) for e in eps.values()}
    if len(seasons) != 1 or 0 in seasons:
        return
    taken = {int(e.get("id") or 0) for v in vids for e in v.get("episodes") or []}
    twice = []
    by_no = {int(e.get("episodeNumber") or 0): (i, e) for i, e in eps.items()}
    for v in vids:
        if v.get("episodes"):
            continue
        name = os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]
        name = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)
        found = _file_numbers(name)
        if len(found) != 1:
            continue
        n = found.pop()
        if n not in by_no:
            continue
        i, e = by_no[n]
        if i in taken and _RE_JP_NO.search(name):
            twice.append(v)   # episodes 87-91 are in the pack twice, once under a Japanese name
        if i in taken or e.get("hasFile"):
            continue
        taken.add(i)
        v["episodes"] = [{"id": i, "seasonNumber": e.get("seasonNumber"), "episodeNumber": n, "hasFile": e.get("hasFile"),
                          "monitored": e.get("monitored", True)}]
    vids[:] = [v for v in vids if v not in twice]


def _number_whole_run(items, eps, rel_title):
    """A pack of a whole show that cuts it into seasons of its own: '[DragsterPS] Saint Seiya 001-114' holds S01E01-15,
    S02E01-16..., so its S03E01 is episode 32, not TheTVDB's S03E01. When the name says 1-N, there are exactly N
    videos, and the show's episodes grabbed for it are 1-N, the files in order are those episodes. -> bool"""
    rng = _episode_range(rel_title or "")
    vids = [i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)]
    if not rng or rng[0] != 1 or len(vids) != rng[1] or rng[1] < 20:
        return False
    by_abs = {int(e.get("absoluteEpisodeNumber") or 0): (i, e) for i, e in eps.items()}
    if not all(n in by_abs for n in range(1, rng[1] + 1)):
        return False
    keyed = []
    for v in vids:
        m = _re.search(r"\bS(\d{1,2})E(\d{1,3})\b", os.path.basename(str(v["path"])), _re.I)
        if not m:
            return False
        keyed.append(((int(m.group(1)), int(m.group(2))), v))
    own = [k for k, _ in keyed]
    if len(set(own)) != len(own) or set(own) == {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)) for e in eps.values()}:
        return False   # the same seasons as TheTVDB: Sonarr reads it right
    for n, (_, v) in enumerate(sorted(keyed, key=lambda kv: kv[0]), 1):
        i, e = by_abs[n]
        v["episodes"] = [{"id": i, "seasonNumber": e.get("seasonNumber"), "episodeNumber": e.get("episodeNumber"), "hasFile": e.get("hasFile"),
                          "monitored": e.get("monitored", True)}]
        v["rejections"] = []
    return True


def _imported_before(download_id):
    """Files of this download that went in once already. An episode empty again after that means the file was taken out
    for being another episode (Saint Seiya's S03E01 went in and out five times in a day). -> {file name}"""
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(download_id))}&pageSize=1000", timeout=60) or {}
    except Exception:
        return set()
    return {os.path.basename(str((x.get("data") or {}).get("droppedPath") or "")) for x in (h.get("records") or [])
            if x.get("eventType") == "downloadFolderImported"} - {""}


_RE_ZERO_FILE = _re.compile(r"(?<![A-Za-z0-9.])00(?:v\d)?(?![A-Za-z0-9.])")


def _drop_extra_copies(vids):
    """Files that must not stop the rest of a download from going in:
      - the same episode in several sizes ('Galaxy Tylor - 06 [480p]', '[720p]' and '[1080p]' in one download): only
        the best one is kept;
      - a file numbered 00 that Sonarr found no episode for (Crystania's 2 GB '00v2' is its film), beside files it did
        place. -> [files]"""
    if any(v.get("episodes") for v in vids):
        vids = [v for v in vids if v.get("episodes") or not _RE_ZERO_FILE.search(
            _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]).replace("_", " "))]

    def size(v):
        m = _re.search(r"(?<!\d)(\d{3,4})p\b", os.path.basename(str(v.get("path") or "")))
        res = int(m.group(1)) if m else int((((v.get("quality") or {}).get("quality") or {}).get("resolution")) or 0)
        return res, int(v.get("size") or 0)

    def bare(v):
        n = os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]
        return _re.sub(r"\[[^\]]*\]|\([^)]*\)|\b\d{3,4}p\b", " ", n).strip().lower()
    best = {}
    for v in vids:
        ids = tuple(sorted(int(e["id"]) for e in v.get("episodes") or [] if e.get("id")))
        k = (ids, bare(v))   # the same name apart from the size: two different names for one episode stay a conflict
        if ids and (k not in best or size(v) > size(best[k])):
            best[k] = v
    keep = {id(v) for v in best.values()}
    return [v for v in vids if not v.get("episodes") or id(v) in keep]


def _pack_extra_ok(item, rel_title):
    """A pack's file for episodes Sonarr didn't list in the grab ('E01-04' grabbed for E04, 'Seasons 01-02' grabbed for
    S01E01-02) still goes in when those episodes are empty and monitored and the name says so plainly: the file is
    named SxxEyy for exactly them, or the release's 'a-b' range covers them."""
    epl = item.get("episodes") or []
    if not epl or any(e.get("hasFile") or not e.get("monitored", True) or int(e.get("seasonNumber") or 0) == 0 for e in epl):
        return False
    name = os.path.basename(str(item.get("path") or ""))
    if all(_re.search(rf"\bS0*{int(e['seasonNumber'])}E0*{int(e['episodeNumber'])}\b", name, _re.I) for e in epl):
        return True
    t = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", rel_title)
    t = _re.sub(r"(?i)\b\d{3,4}p\b|\b(?:19|20)\d\d\b", " ", t)
    rng = [(int(a), int(b)) for a, b in _re.findall(r"(?<![\d.])(\d{1,3})\s*(?:-|~)\s*(\d{1,3})(?![\d.])", t) if int(a) < int(b)]
    return len(rng) == 1 and all(rng[0][0] <= int(e["episodeNumber"]) <= rng[0][1] for e in epl)


_RE_NO_IMPORT = _re.compile(r"not an? (?:custom format )?upgrade|sample|already imported|existing file on disk|no files found|"
                           r"unpack|password|not enough free space", _re.I)
# refusals that belong to one file of a pack: that file is left out, the others still go in
_RE_PER_FILE = _re.compile(r"(?i)\bsample\b|already imported|existing file on disk|not an? (?:custom format )?upgrade")
_RE_COUR = _re.compile(r"\b(?:part|cour)\s*\d|\b\d+(?:st|nd|rd|th)\s+(?:season|cour)\b", _re.I)


def _sample_on_short(msgs, series_id):
    """Sonarr's only objection is 'Sample', for a short-form show or one it has no runtime for: Sonarr judges a sample
    against the show's episode length, so a real 3.5-minute episode of a 3-minute show (Irresponsible Galaxy Tylor,
    2017, runtime 0 on record) looks like one. Video files under 50 MB still never count. -> bool"""
    if not series_id or not _re.search(r"\bsample\b", msgs or "", _re.I):
        return False
    if _RE_NO_IMPORT.search(_re.sub(r"(?i)\bsample\b", " ", msgs or "")):
        return False   # anything else wrong too
    ser = config.ttl_cached(f"sonarr_series:{int(series_id)}", 3600,
                            lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(series_id)}", timeout=30) or {})
    return int(ser.get("runtime") or 0) <= 10


def import_blocked_regular():
    """Regular episodes (S01+) Sonarr won't import on its own ('matched to series by ID', 'not found in the grabbed
    release'): imported when Sonarr's own reading of every video file agrees with the episodes it grabbed the download
    for, every one of those episodes is still empty, and the release isn't a split-cour name ('Part 2 - 10' is episode
    23, not 10). All files of a download go in one import. Shoko's hash audit checks them afterwards. -> imported"""
    if not config.ANIME_SONARR_URL:
        return 0
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000&includeEpisode=true&includeUnknownSeriesItems=true", timeout=90) or {}
    by_dl = {}
    for x in q.get("records") or []:
        if not x.get("downloadId"):
            continue
        if not x.get("seriesId") and x.get("trackedDownloadState") == "importBlocked":
            # Sonarr lost which series it was ('[Erai-raws] Youkoso Japari Park - 28', or a whole pack grabbed for a
            # season: '[ScarletNeko] Puni Puni Poemy [480p][AV1]', 'Trava - Fist Planet'): its grab records still say
            # which regular episodes of which series
            recs = _grab_records(x["downloadId"])
            if not recs or len({r["seriesId"] for r in recs}) != 1:
                continue
            for g in recs:
                by_dl.setdefault(x["downloadId"], []).append(dict(x, seriesId=g["seriesId"], episodeId=g["episodeId"],
                                                                  episode=g.get("episode") or {}, _unknown=True))
            continue
        by_dl.setdefault(x["downloadId"], []).append(x)
    done, claimed, claimed_by, series_cache = 0, set(), set(), {}
    for dl, rows in by_dl.items():
        r0 = rows[0]
        if ova.grab_for(r0.get("title"), dl):
            continue   # imported by its number in the special's own anime (ova.import_grabs)
        msgs0 = " ".join(m for r in rows for st in r.get("statusMessages") or [] for m in st.get("messages") or [])
        short = _sample_on_short(msgs0, r0.get("seriesId"))
        if (any(r.get("trackedDownloadState") not in (("importBlocked", "importPending") if short else ("importBlocked",)) for r in rows)
                or not r0.get("seriesId")):
            continue
        eps = {int(r["episodeId"]): r.get("episode") or {} for r in rows if r.get("episodeId")}
        if eps and set(eps) <= claimed and parser.norm_title(r0.get("title") or "") in claimed_by:
            # the same episodes grabbed again (parallel searches can each grab one batch): one copy is being
            # imported, so this one only wastes space; nothing is blocklisted, it is the same release
            done += _remove_queue(r0, blocklist=False, why="a second copy of a download already being imported for the same episodes")
            continue
        if r0.get("_unknown") and eps and all((e.get("hasFile") or _ep_has_file(i)) for i, e in eps.items()):
            # every episode it was grabbed for has its file now (imported from the folder): only a leftover copy
            done += _remove_queue(r0, blocklist=False, why="its episodes were already imported from the download folder")
            continue
        msgs = " ".join(m for r in rows for st in r.get("statusMessages") or [] for m in st.get("messages") or [])
        grabbed_specials = {i for i, e in eps.items() if int(e.get("seasonNumber") or 0) == 0 and not e.get("hasFile")}
        eps = {i: e for i, e in eps.items() if int(e.get("seasonNumber") or 0) > 0}   # specials have their own fix
        if ((not eps and not grabbed_specials) or (all(e.get("hasFile") for e in eps.values()) and not grabbed_specials)
                or (_RE_NO_IMPORT.search(_RE_PER_FILE.sub(" ", msgs) if len(rows) > 1 else msgs) and not short)
                or _RE_COUR.search(r0.get("title") or "")):
            # in a pack, one file Sonarr calls a sample (Tenchi's 230 MB '13.5') no longer blocks the others: that
            # file alone is left out below
            continue
        verdict = _release_is_series(r0, series_cache)
        if verdict != "same" and r0.get("_unknown"):
            # Sonarr grabbed it for this series itself and the name carries the whole series title ('Puni Puni Poemy'
            # plus its Japanese title, which the word check can't place)
            ser = series_cache.get(int(r0["seriesId"])) or http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(r0['seriesId'])}", timeout=30) or {}
            st = _stem_tokens(_re.sub(r"\s*\(\d{4}\)\s*$", "", ser.get("title") or ""))
            if st and st <= _stem_tokens(r0.get("title") or "") and verdict != "other":
                verdict = "same"
        if verdict == "other":
            # the name is another show ('Getter Robo Arc' grabbed for Getter Robo): never imported; replaced
            if _remove_queue(r0, blocklist=True, why="its name is a different show than the one it was grabbed for"):
                missing = sorted(i for i, e in eps.items() if not e.get("hasFile") and e.get("monitored", True))
                if missing:
                    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": missing}, timeout=60)
                done += 1
            continue
        by_files = False
        if verdict != "same":
            sns = {int(e.get("seasonNumber") or 0) for e in eps.values()}
            ser = series_cache.get(int(r0["seriesId"])) or {}
            names = [ser.get("title") or ""] + [a.get("title") or "" for a in ser.get("alternateTitles") or []] + list(ser.get("_anidb") or [])
            if len(sns) != 1 or not _names_show_and_season(r0.get("title") or "", names, next(iter(sns))):
                continue
            by_files = True   # only when the files are exactly that season's episodes too (below)
        filled = {i for i, e in eps.items() if e.get("hasFile")}
        try:
            items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={int(r0['seriesId'])}"
                                      "&filterExistingFiles=false", timeout=60) or []
        except Exception:
            continue
        whole, rng = False, _episode_range(r0.get("title") or "")
        if rng and rng[0] == 1 and rng[1] >= 20 and rng[1] == sum(str(i.get("path") or "").lower().endswith(_VIDEO) for i in items):
            run = _first_run(http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(r0['seriesId'])}", timeout=60) or [], rng[1])
            own = {int(e["id"]): e for e in run or []}
            whole = bool(own) and _number_whole_run(items, own, r0.get("title") or "")
            if whole:
                eps = own
                filled = {i for i, e in eps.items() if e.get("hasFile")}
        if not whole and r0.get("seriesId"):
            whole = _number_own_title(items, eps, http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(r0['seriesId'])}", timeout=30) or {})
        if not whole and len(items) >= 3:
            ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(r0['seriesId'])}", timeout=30) or {}
            names = [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or []]
            if any(_re.search(r"\d\s*$", t or "") for t in names):
                pairs = dict(_numbered_after_title([i["path"] for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)], names,
                                                   http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(r0['seriesId'])}", timeout=60) or []))
                if pairs:
                    items = [dict(i, episodes=[pairs[i["path"]]], rejections=[]) for i in items if i.get("path") in pairs]
                    eps, filled, whole = {int(e["id"]): e for e in pairs.values()}, set(), True
        before = _imported_before(dl)
        items = [i for i in items if os.path.basename(str(i.get("path") or "")) not in before]
        vids = [i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO) and int(i.get("size") or 0) > 50e6
                and not any(_RE_PER_FILE.search(str(x.get("reason") or "")) and not (short and "sample" in str(x.get("reason") or "").lower())
                            for x in i.get("rejections") or [])]
        # openings, endings and promos in a pack never go in, and never block the episodes (Macross II's NCOP, NCED,
        # 'BD Box CM' kept episodes 01 and 06 out)
        vids = [v for v in vids if not _RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(v.get("path") or "")))[0])]
        bare = whole or _number_bare_season(vids, eps)
        if by_files and not bare:
            continue
        if not bare:
            vids = _number_by_title(vids, int(r0["seriesId"]), eps)
            _number_unread_files(vids, eps)
            _number_some_unread(vids, eps)
        vids = _without_bonus(_drop_extra_copies(vids), eps)
        plan, used, ok = [], set(), bool(vids)
        for v in vids:
            ids = {int(e["id"]) for e in v.get("episodes") or [] if e.get("id")}
            if any(int(e.get("seasonNumber") or 0) == 0 for e in v.get("episodes") or []):
                if _RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]):
                    continue   # 'Magi - NCOP2', 'Gantz - NCOP3': an opening video Sonarr reads as a special
                # a special inside a season pack: only when Sonarr reads it as exactly one special that it grabbed
                # this download for, still empty; any other special is left for the specials fix
                regular = sorted(int(x.get("size") or 0) for x in vids if not any(int(e.get("seasonNumber") or 0) == 0 for e in x.get("episodes") or []))
                tiny = bool(regular) and int(v.get("size") or 0) < 0.25 * regular[len(regular) // 2]
                # an opening/ending video ('Magi - NCOP', 170 MB beside 1 GB episodes) is never the special
                if len(ids) == 1 and ids <= grabbed_specials and not ids & (used | claimed) and not tiny:
                    used |= ids
                    qual = v.get("quality") if ((v.get("quality") or {}).get("quality") or {}).get("id") else r0.get("quality")
                    plan.append({"path": v["path"], "seriesId": int(r0["seriesId"]), "episodeIds": sorted(ids), "quality": qual,
                                 "languages": v.get("languages") or r0.get("languages") or [], "releaseGroup": v.get("releaseGroup") or "",
                                 "downloadId": dl, "indexerFlags": 0})
                continue
            if ids and not ids <= set(eps):
                if all(e.get("hasFile") for e in v.get("episodes") or []):
                    continue   # a pack file for an episode another download already filled
                if _pack_extra_ok(v, r0.get("title") or ""):
                    eps.update({int(e["id"]): e for e in v.get("episodes") or [] if e.get("id")})
            if not ids or not ids <= set(eps) or ids & used:
                ok = False
                break
            if ids & (filled | claimed):
                # another download already filled (or is filling) this episode: only the still-empty episodes go in
                continue
            used |= ids
            qual = v.get("quality") if ((v.get("quality") or {}).get("quality") or {}).get("id") else r0.get("quality")
            plan.append({"path": v["path"], "seriesId": int(r0["seriesId"]), "episodeIds": sorted(ids), "quality": qual,
                         "languages": v.get("languages") or r0.get("languages") or [], "releaseGroup": v.get("releaseGroup") or "",
                         "downloadId": dl, "indexerFlags": 0})
        if not ok or not plan:
            continue
        claimed |= used
        claimed_by.add(parser.norm_title(r0.get("title") or ""))
        arrs.manual_import("sonarr", plan)
        config.diag_log("QUEUE_DECIDE", f"Imported '{r0.get('title')}' ({len(plan)} file(s)"
                                        + (f"; {len(vids) - len(plan)} left out: already filled, or a special" if len(plan) < len(vids) else "")
                                        + "): Sonarr's reading of the files matches the "
                                        f"episodes it was grabbed for, all still empty")
        done += 1
    return done


_orphan_last = 0.0
ORPHAN_MIN_HOURS = 2         # a finished download Sonarr lost track of is looked at after this long


def _learn_download_roots():
    """Each download client's 'completed' folder for this Sonarr category, learned from the queue's own output paths
    ('/downloads/sabnzbd/complete/anime-sonarr/<release>'). -> {client: root}"""
    roots = json.loads(db.get_setting("orphan_roots", "{}") or "{}")
    try:
        q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=200", timeout=30) or {}
        for r in q.get("records") or []:
            out, cl = str(r.get("outputPath") or "").rstrip("/"), r.get("downloadClient") or ""
            if out and cl and "/" in out:
                roots[cl] = out.rsplit("/", 1)[0] + "/"
        db.set_setting("orphan_roots", json.dumps(roots))
    except Exception:
        pass
    return roots


def _file_title(v):
    """The episode title a file carries after its show name and number: 'Souten No Ken  S2 Death Sentence! The
    Fallen Palm' -> 'Death Sentence! The Fallen Palm', 'Souten No Ken  17 A Trick of Fate' -> 'A Trick of Fate'."""
    name = os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]
    name = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)
    m = _re.search(r"(?:\bS\d{1,2}\b|\b\d{1,3}(?:\.\d)?\b)\s*[-–_. ]*\s*(.+)$", name)
    return (m.group(1) if m else "").strip(" -_.")


def _best_title_ep(t, eps):
    """The one episode whose title is the file's: the highest word overlap, clearly above the runner-up
    ('The Aura of Hokuto Soukaken' is 'The Aura of Hokuto Sokaken', not 'Hokuto VS Hokuto'). -> episode or None"""
    tt = audit._title_tokens(t)
    if len(tt) < 2:
        return None
    scored = sorted(((len(tt & audit._title_tokens(e.get("title") or "")) / max(len(tt), len(audit._title_tokens(e.get("title") or "")) or 1), e)
                     for e in eps), key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.6 or (len(scored) > 1 and scored[1][0] >= scored[0][0] - 0.2):
        return None
    return scored[0][1]


def _fix_by_title(vids, series_id):
    """A pack numbered its own way: the DVD 'Souten No Ken (2006 DVD)' puts four episodes TVDB has at 16, 17, 18 and
    21 last, as 'S1'..'S4', so its '16 An Undaunted Offering of Flowers' is TVDB's episode 19, not 16. When every
    file's title names exactly one still-empty episode, one to one, the titles decide for the whole pack; otherwise
    only files Sonarr couldn't number are given the episode their title names. -> vids"""
    try:
        allep = config.ttl_cached(f"sonarr_eps:{int(series_id)}", 600,
                                  lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=60) or [])
    except Exception:
        return vids
    empty = [e for e in allep if int(e.get("seasonNumber") or 0) > 0 and not e.get("hasFile")]
    def setep(v, e):
        v["episodes"] = [{"id": int(e["id"]), "seasonNumber": e.get("seasonNumber"), "episodeNumber": e.get("episodeNumber"),
                          "hasFile": False, "title": e.get("title")}]
        v["rejections"] = []
    # the title decides where it names one episode; Sonarr's own number stands for files whose title names none.
    # Every file must end up on its own episode, or nothing changes.
    plan = []
    for v in vids:
        e = _best_title_ep(_file_title(v), empty)
        if e:
            plan.append((v, e))
        elif len(v.get("episodes") or []) == 1 and not v.get("rejections"):
            plan.append((v, None))
        else:
            return vids
    ids = [int(e["id"]) if e else int(v["episodes"][0]["id"]) for v, e in plan]
    if len(ids) != len(set(ids)):
        return vids
    for v, e in plan:
        if e:
            setep(v, e)
    return vids


ORPHAN_TRIES = 4
ORPHAN_RETRY_HOURS = 2


def _by_own_title(vids, ser, eps):
    """The videos of a finished download with the episodes their season's own title and number say, when that holds for
    every one of them. -> [video with "episodes"] or []"""
    if not vids or not _season_titles(ser) or any(_RE_RAWS.search(os.path.basename(str(v.get("path") or ""))) for v in vids):
        return []
    hit = own_title_files([os.path.basename(str(v["path"])) for v in vids], ser, eps)
    out = [dict(v, episodes=[hit[os.path.basename(str(v["path"]))]]) for v in vids if os.path.basename(str(v["path"])) in hit]
    return out if len(out) == len(vids) else []


def import_orphaned(days=5):
    """A download that finished but that Sonarr dropped from its queue without importing or failing it ('[Lake Fansub]
    Trava - 01-04.mkv', grabbed for all five parts, holding four): its folder is still in the download client's
    'completed' folder. Imported when Sonarr reads every video file as still-empty episodes of the series it was
    grabbed for, with no objection. -> number imported"""
    global _orphan_last
    if not config.ANIME_SONARR_URL:
        return 0
    roots = _learn_download_roots()   # every watcher pass: the queue only shows a client's folder while it downloads
    if time.time() - _orphan_last < 1800:
        return 0
    _orphan_last = time.time()
    if not roots:
        return 0
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * _DAY))
    try:
        hist = (http_pool.arr_req("sonarr", "GET", f"/api/v3/history/since?date={since}", timeout=60) or [])
    except Exception:
        return 0
    queued = {x.get("downloadId") for x in (http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}).get("records") or []}
    by_dl = {}
    for h in hist:
        if h.get("downloadId"):
            by_dl.setdefault(h["downloadId"], []).append(h)
    done = 0
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS orphan_tried (download_id TEXT PRIMARY KEY, tried_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        cols = [r[1] for r in c.execute("PRAGMA table_info(orphan_tried)")]
        if "tries" not in cols:
            c.execute("ALTER TABLE orphan_tried ADD COLUMN tries INTEGER DEFAULT 1")
            c.execute("ALTER TABLE orphan_tried ADD COLUMN last_try REAL DEFAULT 0")
        # tried before: again after ORPHAN_RETRY_HOURS, up to ORPHAN_TRIES times. A first look can come while the
        # client is still unpacking ('Souten No Ken (2006 DVD)', 26 episodes, then read cleanly an hour later)
        tried = {r[0] for r in c.execute("SELECT download_id, tries, last_try FROM orphan_tried")
                 if int(r[1] or 1) >= ORPHAN_TRIES or time.time() - float(r[2] or 0) < ORPHAN_RETRY_HOURS * 3600}
    rescued = set()
    for dl, evs in by_dl.items():
        kinds = {str(e.get("eventType")) for e in evs}
        if dl in queued or dl in tried or not kinds or not kinds <= {"grabbed", "downloadFailed"} or "grabbed" not in kinds:
            continue   # imported, ignored, or still tracked
        g = next(e for e in evs if str(e.get("eventType")) == "grabbed")
        if time.time() - _utc(g.get("date")) < ORPHAN_MIN_HOURS * 3600:
            continue
        d = g.get("data") or {}
        root = roots.get(d.get("downloadClient") or "") or roots.get(d.get("downloadClientName") or "")
        title = g.get("sourceTitle") or ""
        if root and "downloadFailed" in kinds:
            if g.get("seriesId") in rescued:
                continue   # two failed downloads of one show: the import just sent has to finish first
            ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(g.get('seriesId') or 0)}", timeout=30) or {}
            if not _season_titles(ser):
                continue
            with db.db_conn() as c:      # one look: the files don't change any more
                c.execute("INSERT OR REPLACE INTO orphan_tried (download_id, tries, last_try) VALUES (?, ?, ?)", (dl, ORPHAN_TRIES, time.time()))
            if _rescue_own_title([g], root, ser):
                rescued.add(g.get("seriesId"))
                done += 1
            continue
        if not root or not title or "/" in title:
            continue
        with db.db_conn() as c:
            c.execute("INSERT INTO orphan_tried (download_id, tries, last_try) VALUES (?, 1, ?) "
                      "ON CONFLICT(download_id) DO UPDATE SET tries=orphan_tried.tries + 1, last_try=excluded.last_try", (dl, time.time()))
        try:
            items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?folder={urllib.parse.quote(root + title)}&filterExistingFiles=false",
                                      timeout=60) or []
        except Exception:
            items = []
        vids = [i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO) and int(i.get("size") or 0) > 50e6
                and not _RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(i.get("path") or "")))[0])]
        sid = int(g.get("seriesId") or 0)
        vids = _fix_by_title(vids, sid)
        ok = bool(vids) and all(int((v.get("series") or {}).get("id") or 0) == sid and v.get("episodes") and not v.get("rejections")
                                and all(not e.get("hasFile") for e in v["episodes"]) for v in vids)
        ids = [int(e["id"]) for v in vids for e in v.get("episodes") or []]
        if not vids and sid not in rescued:
            # no folder of the release's name: 'Hunter x Hunter: OVA  Season 1' lies in 'HxH_OVA'
            try:
                ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
                if _season_titles(ser) and _rescue_own_title([g], root, ser):
                    rescued.add(sid)
                    done += 1
            except Exception as ex:
                print(f"[WARN] Finished download '{title[:60]}': {str(ex)[:100]}")
        if vids and not ok:
            # Sonarr can't read the name ('Getter Robo Go - 02' for its Getter Robo): 30 finished episodes lay in their folders
            try:
                ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
                hit = _by_own_title(vids, ser, config.ttl_cached(f"orphan_eps:{sid}", 60, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []))
            except Exception:
                hit = []
            if hit:
                vids, ok = hit, True
                ids = [int(e["id"]) for v in vids for e in v["episodes"]]
        if not ok or len(ids) != len(set(ids)):
            continue
        files = [{"path": v["path"], "seriesId": sid, "episodeIds": [int(e["id"]) for e in v["episodes"]], "quality": v.get("quality"),
                  "languages": v.get("languages") or [], "releaseGroup": v.get("releaseGroup") or "", "indexerFlags": 0} for v in vids]
        arrs.manual_import("sonarr", files)
        config.diag_log("QUEUE_DECIDE", f"Imported '{title}' ({len(files)} file(s)): finished download Sonarr had lost track of")
        done += 1
    return done


_RE_CREDITS_FILE = _re.compile(r"(?<![A-Za-z])(?:NC)?(?:OP|ED)\d*(?![A-Za-z])|(?<![A-Za-z])(?:menu|trailer|pv|cm|preview|creditless)(?![A-Za-z])", _re.I)


def own_title_files(names, ser, eps):
    """Which open episodes the videos in a folder are, by the season's own title on every one of them. The torrent
    'Hunter x Hunter: Greed Island Final' held '[Yellow-Flash] Hunter X Hunter - Greed Island - 01' to 08: season 3, not the
    'Final' it was called. Every file but openings and endings has to say the same season and a number of its own.
    -> {file name: episode} or {}"""
    out, seasons, by_no = {}, set(), {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)): e for e in eps}
    for n in names:
        stem = os.path.splitext(n)[0]
        if _RE_CREDITS_FILE.search(_re.sub(r"\[[^\]]*\]", " ", stem).replace("_", " ")):
            continue
        sn, num = _own_title_season(stem, ser), _own_title_number(stem)
        e = by_no.get((sn, num[0])) if sn and num and num[0] == num[1] else None
        if not e:
            return {}
        seasons.add(sn)
        out[n] = e
    ids = [int(e["id"]) for e in out.values()]
    if len(seasons) != 1 or len(set(ids)) != len(ids):
        return {}
    return {n: e for n, e in out.items() if not e.get("hasFile") and e.get("monitored", True)}


def _rescue_own_title(evs, root, ser):
    """A download given up on, looked at again by its files: its folder needn't have the release's name. -> files imported"""
    ls = lambda p: http_pool.arr_req("sonarr", "GET", f"/api/v3/filesystem?includeFiles=true&path={urllib.parse.quote(p)}", timeout=60) or {}
    eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or []
    for d in ls(root).get("directories") or []:
        vids = [f["name"] for f in ls(d["path"]).get("files") or [] if str(f.get("name") or "").lower().endswith(_VIDEO)]
        hit = own_title_files(vids, ser, eps) if vids and _own_title_season(os.path.splitext(vids[0])[0], ser) else {}
        if not hit or _foreign_only(" ".join(vids)) or any(_RE_RAWS.search(v) for v in vids):
            continue
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?folder={urllib.parse.quote(d['path'].rstrip('/'))}&filterExistingFiles=false", timeout=90) or []
        files = [{"path": i["path"], "seriesId": int(ser["id"]), "episodeIds": [int(hit[n]["id"])], "quality": i.get("quality"), "languages": i.get("languages") or [],
                  "releaseGroup": i.get("releaseGroup") or "", "indexerFlags": 0} for i in items for n in [os.path.basename(str(i.get("path") or ""))] if n in hit]
        if files:
            arrs.manual_import("sonarr", files, "copy" if "torrent" in root else "move")   # a torrent goes on seeding
            config.diag_log("QUEUE_DECIDE", f"Imported {len(files)} file(s) of '{ser.get('title')}' from '{d['name']}': given up on as '{evs[0].get('sourceTitle')}', "
                                            "but every file names open episodes by the season's own title")
            return len(files)
    return 0


STALL_HOURS = 24              # a download with a warning (stalled, no seeds/connections) this long is replaced
SLOW_DAYS = 7                 # still downloading after this long is replaced
BLOCKED_DECIDE_HOURS = 72     # anything still blocked at import after this long gets a decision
FLAGGED_BLOCKED_HOURS = 2     # ... or after this long when the grab guard also flagged it


def _age_hours(rec):
    try:
        return (time.time() - _utc(rec.get("added"))) / 3600
    except Exception:
        return 0


def _holds_another_show(download_id, rec):
    """Every video in the download names a numbered episode of something else: '[HorribleSubs] Yowamushi Pedal - 38' held
    'The.Mallorca.Files.S03E07.Madre'. -> bool"""
    try:
        sid = int(rec.get("seriesId") or 0)
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(str(download_id))}&filterExistingFiles=false", timeout=60) or []
    except Exception:
        return False
    names = [os.path.basename(str(i.get("path") or "")) for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)]
    tgt = {"title": ser.get("title") or "", "tvdb_id": ser.get("tvdbId"), "alt_titles": [a.get("title") for a in ser.get("alternateTitles") or [] if a.get("title")]}
    return bool(ser and names) and all(_re.search(r"\bS\d{1,2}E\d{1,4}\b", n, _re.I) and len(audit._title_tokens(audit._release_show_title(n))) >= 2
                                       and audit.release_title_score(n, tgt) == 0 for n in names)


def _is_a_special(names, own, lookup=None):
    """Files grabbed for regular episodes that carry the exact name of a special, OVA or film: '[HorribleSubs]
    Osomatsu-san - Ouma de Kobanashi - 01' was listed as 'Mr. Osomatsu - 01'. -> its title or None"""
    if lookup is None:
        from . import animedb
        lookup = animedb.lookup_title
    found = set()
    for n in names:
        nt = _show_name(os.path.splitext(n)[0])
        hits = lookup(nt) if nt and nt not in own else []
        if not hits or any(str(h.get("type") or "").upper() not in ("SPECIAL", "OVA", "MOVIE") for h in hits):
            return None
        found.add(hits[0]["title"])
    return next(iter(found)) if len(found) == 1 else None


def _holds_a_special(download_id, rows):
    """-> the title of the special a download for regular episodes really is, or None"""
    if not rows[0].get("seriesId") or any(int((r.get("episode") or {}).get("seasonNumber") or 0) < 1 for r in rows):
        return None
    try:
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(rows[0]['seriesId'])}", timeout=30) or {}
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(str(download_id))}&filterExistingFiles=false", timeout=60) or []
        own = {parser.norm_title(_re.sub(r"\s*\(\d{4}\)\s*$", "", t or "")) for t in [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or []]} | set(_season_titles(ser))
        return _is_a_special([os.path.basename(str(i.get("path") or "")) for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)], own)
    except Exception:
        return None


_RE_SPAN = _re.compile(r"\bS00E(\d{1,3})-E?(\d{1,3})\b", _re.I)


def renumbered_pack(title, names):
    """A pack of specials that counts from 1 where the release was taken for S00E02-E03: '[Moxie] xxxHOLiC - S00E01' and
    '- S00E02' are its first and second half, S00E02 and S00E03. Only when the files count on without a gap, as many as
    the span has. -> {name: episode number} or {}"""
    m = _RE_SPAN.search(title or "")
    nums = {n: _re.findall(r"\bS00E(\d{1,3})(?![-\dE])", n, _re.I) for n in names}
    if not m or any(len(v) != 1 for v in nums.values()):
        return {}
    a, b = int(m.group(1)), int(m.group(2))
    order = sorted(nums, key=lambda n: int(nums[n][0]))
    got = [int(nums[n][0]) for n in order]
    if b <= a or got == list(range(a, b + 1)) or len(got) != b - a + 1 or got != list(range(got[0], got[0] + len(got))):
        return {}
    return {n: a + i for i, n in enumerate(order)}


def fix_renumbered_packs(dry=False):
    """Sonarr takes the files of such a pack by their own numbers: the second half came in as the first, and the first
    stayed blocked. The file it took moves to its episode, the rest is imported. -> [(name, episode number)]"""
    if not config.ANIME_SONARR_URL:
        return []
    q = (http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}).get("records") or []
    _watch = lambda ids, on: ids and http_pool.arr_req("sonarr", "PUT", "/api/v3/episode/monitor", payload={"episodeIds": ids, "monitored": on}, timeout=60)
    out = []
    for r in {x.get("downloadId"): x for x in q}.values():
        msgs = " ".join(m for st in r.get("statusMessages") or [] for m in st.get("messages") or [])
        sid, dl = int(r.get("seriesId") or 0), r.get("downloadId")
        if r.get("trackedDownloadState") not in ("importBlocked", "importPending") or not (sid and dl) or "was unexpected considering" not in msgs or not _RE_SPAN.search(r.get("title") or ""):
            continue
        try:
            items = [i for i in http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(str(dl))}&filterExistingFiles=false", timeout=60) or []
                     if str(i.get("path") or "").lower().endswith(_VIDEO) and int(i.get("size") or 0) > 50e6]
            hist = (http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(dl))}&eventType=3&pageSize=200", timeout=30) or {}).get("records") or []
            taken = {os.path.basename(str(h["data"].get("droppedPath") or "")): h["data"].get("importedPath") for h in hist if (h.get("data") or {}).get("droppedPath")}
            left = {os.path.basename(i["path"]): i for i in items}
            plan = renumbered_pack(r["title"], set(left) | set(taken))
            if not plan:
                continue
            ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
            load = lambda: {int(e["episodeNumber"]): e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}&seasonNumber=0", timeout=60) or []}
            eps = load()
            files = {f["path"]: f for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=60) or []}
            moves = [(n, files.get(p)) for n, p in taken.items() if n in plan]
            mine = {int(f["id"]) for _, f in moves if f}
            if any(not f for _, f in moves) or any(k not in eps or (eps[k].get("hasFile") and int(eps[k].get("episodeFileId") or 0) not in mine) for k in plan.values()):
                continue   # an episode of the span has another file: nothing is moved over it
            out += sorted(plan.items())
            if dry:
                continue
            moves = [(n, f) for n, f in moves if int(eps[plan[n]].get("episodeFileId") or 0) != int(f["id"])]
            held = [int(eps[k]["id"]) for k in plan.values() if eps[k].get("monitored")]
            try:
                if moves:
                    _watch(held, False)     # the emptied slot is filled below, not searched again
                    for n, f in moves:
                        with db.db_conn() as c:   # its link in Shoko was made for the wrong episode
                            p = c.execute("SELECT file_id, source FROM proposals WHERE status='approved' AND rel_path LIKE ?", ("%" + os.path.basename(f["path"]),)).fetchone()
                        if p and "+Arr" in (p["source"] or ""):
                            http_pool.shoko_req("DELETE", f"/api/v3/File/{int(p['file_id'])}/Link")
                            with db.db_conn() as c:
                                c.execute("DELETE FROM proposals WHERE file_id=?", (p["file_id"],))
                        cur = next(k for k, e in eps.items() if int(e.get("episodeFileId") or 0) == int(f["id"]))
                        audit.upsert_arr_audit(f"hash:sonarr:{int(f['id'])}", "post_hash", "sonarr", "blatant", ser["title"], f"S00E{cur:02d}", n,
                                               f"The pack counts from its own first episode; Actually belongs in Sonarr S00E{plan[n]:02d}", download_id=dl, arr_file_id=int(f["id"]))
                    ok, msg = audit.execute_sonarr_remap(ser["title"])
                    if not ok:
                        print(f"[WARN] Renumbered pack: {msg}")
                        continue
                    eps = load()
                now = [{"path": i["path"], "seriesId": sid, "episodeIds": [int(eps[plan[n]]["id"])], "quality": i.get("quality"), "languages": i.get("languages") or [],
                        "releaseGroup": i.get("releaseGroup") or "", "indexerFlags": 0} for n, i in left.items() if n not in taken and not eps[plan[n]].get("hasFile")]
                if now:
                    arrs.manual_import("sonarr", now)
                config.diag_log("QUEUE_DECIDE", f"'{r['title'][:90]}' counts from 1: " + ", ".join(f"{n[:50]} -> S00E{k:02d}" for n, k in sorted(plan.items())))
            finally:
                if moves:
                    _watch(held, True)
        except Exception as ex:
            print(f"[WARN] Renumbered pack '{str(r.get('title'))[:60]}': {str(ex)[:120]}")
    return out


def _without_the_special(names, wanted, specials):
    """Nothing in a blocked download can be the special it was taken for: only extras ('Clean Ending', 'Pandoradio 3',
    all of a few MB), or the whole season and other specials. names = [(file name, bytes, season Sonarr reads or None)],
    wanted and specials = titles. -> what it holds, or None"""
    left, regular = [], 0
    for n, size, season in names:
        stem = os.path.splitext(n)[0]
        if _RE_EXTRA_FILE.search(stem) or size < 50e6:
            continue
        if season:
            regular += 1
            continue
        t = _file_title({"path": n}) or stem
        eps = [{"title": x} for x in specials]
        words = audit._title_tokens(t)
        named = [x for x in specials if len(words) >= 2 and words <= audit._title_tokens(x)]
        hit = _best_title_ep(t, eps) or ({"title": named[0]} if len(named) == 1 else None)
        if not hit or hit["title"] in wanted:
            left.append(n)
    if left or not names:
        return None
    if regular:
        return "the regular season" if regular >= 10 and regular > 3 * len(wanted) else None
    return "only extras"


def _no_special_inside(download_id, rows):
    if not rows[0].get("seriesId") or any(int((r.get("episode") or {"seasonNumber": 1}).get("seasonNumber") or 0) for r in rows):
        return None
    try:
        sid = int(rows[0]["seriesId"])
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(str(download_id))}&filterExistingFiles=false", timeout=90) or []
        eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}&seasonNumber=0", timeout=60) or []
        ids = {int(r.get("episodeId") or 0) for r in rows}
        if any((r.get("episode") or {}).get("hasFile") for r in rows) or any(int((r.get("episode") or {}).get("runtime") or 0) < 10 for r in rows):
            return None     # a short special may well be one of the small files
        return _without_the_special([(os.path.basename(str(i.get("path") or "")), int(i.get("size") or 0), max([int(e.get("seasonNumber") or 0) for e in i.get("episodes") or []] or [0]) or None)
                                     for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)],
                                    {e.get("title") or "" for e in eps if int(e["id"]) in ids}, [e.get("title") or "" for e in eps])
    except Exception:
        return None


def decide_stalled_queue():
    """Nothing stays stuck in Sonarr's or Radarr's queue: after the import fixes had their chance, a download that is
    stalled (a warning for 24 h: no seeds, no connections), still downloading after 7 days, failed, or blocked at import
    for 72 h is removed, blocklisted, and its still-missing episodes or movie are searched again. -> decisions"""
    decided = []
    # the grab guard already said these downloads are the wrong material: blocked at import too, so waiting achieves
    # nothing ('Hello World and Another World' for the 3-episode Another World sat blocked for hours)
    with db.db_conn() as c:
        flagged = {r[0] for r in c.execute("SELECT download_id FROM arr_audits WHERE status='open' AND stage='pre_rename' "
                                           "AND COALESCE(download_id,'')<>''")}
    for arr in ("sonarr", "radarr"):
        if not (config.ANIME_SONARR_URL if arr == "sonarr" else config.ANIME_RADARR_URL):
            continue
        q = http_pool.arr_req(arr, "GET", f"/api/v3/queue?pageSize=2000&{'includeEpisode=true&includeUnknownSeriesItems' if arr == 'sonarr' else 'includeMovie'}=true", timeout=60) or {}
        by_dl = {}
        for x in q.get("records") or []:
            by_dl.setdefault(x.get("downloadId") or f"id{x['id']}", []).append(x)
        for dl, rows in by_dl.items():
            if arr == "sonarr" and not rows[0].get("seriesId"):
                rows = _name_lost_rows(rows)
                if not rows[0].get("_lost"):
                    continue   # not a download this Sonarr grabbed: someone's own, left alone
            r0 = rows[0]
            state, status, hrs = r0.get("trackedDownloadState"), (r0.get("status") or "").lower(), _age_hours(r0)
            msgs = "; ".join(m for r in rows for st in r.get("statusMessages") or [] for m in st.get("messages") or []) or r0.get("errorMessage") or ""
            why = None
            if arr == "sonarr" and r0.get("_lost") and state == "importing" and hrs >= 1 and all((r.get("episode") or {}).get("hasFile") for r in rows):
                # imported by import_orphaned; Sonarr never noticed and would show it as 'importing' for ever
                try:
                    keep = config.seed_protected(r0.get("indexer"))
                    http_pool.arr_req(arr, "DELETE", f"/api/v3/queue/{int(r0['id'])}?removeFromClient={'false' if keep else 'true'}&blocklist=false&skipRedownload=true", timeout=60)
                    config.diag_log("QUEUE_DECIDE", f"Sonarr: '{r0.get('title')}' is imported; its leftover entry left the queue")
                except Exception as ex:
                    print(f"[WARN] Leftover queue entry {r0.get('title')}: {ex}")
                continue
            if (state in ("importBlocked", "importPending") or (state == "importing" and r0.get("_lost"))) and hrs >= BLOCKED_DECIDE_HOURS:
                why = f"blocked at import for {int(hrs)} h ({msgs[:120]})"
            elif state in ("importBlocked", "importPending") and dl in flagged and hrs >= FLAGGED_BLOCKED_HOURS:
                why = f"blocked at import for {int(hrs)} h and the grab guard flagged it as the wrong release"
            elif arr == "sonarr" and state in ("importBlocked", "importPending") and hrs >= 1 and "was unexpected considering" in msgs and _holds_another_show(dl, r0):
                why = "the files inside are another show"
            elif arr == "sonarr" and state in ("importBlocked", "importPending") and hrs >= 1 and (sp := _holds_a_special(dl, rows)):
                why = f"it is the special '{sp}', not the episode it was grabbed for"
            elif arr == "sonarr" and state in ("importBlocked", "importPending") and hrs >= 1 and (got := _no_special_inside(dl, rows)):
                why = f"the special isn't in it, {got} is"
            elif arr == "sonarr" and state in ("importBlocked", "importPending") and hrs >= 1 and "upgrade for existing" in msgs and all((r.get("episode") or {}).get("hasFile") for r in rows):
                why = "every episode has a better copy already"
            elif state in ("importBlocked", "importPending") and hrs >= 1 and "no audio tracks" in msgs.lower():
                why = "the file has no sound"   # another copy, not three days of waiting (Tokyo Revengers S04E13)
            elif state == "failedPending" or status == "failed":
                why = f"download failed ({msgs[:120] or status})"
            elif state == "downloading" and hrs >= STALL_HOURS and (r0.get("trackedDownloadStatus") == "warning" or status == "warning"):
                # the client's own warning counts too: Sonarr kept trackedDownloadStatus 'ok' for a qBittorrent torrent
                # 'stalled with no connections' for a day (Grendizer 03 from Johnny-englishsubs)
                why = f"stalled for {int(hrs)} h ({msgs[:120] or 'warning'})"
            elif state == "downloading" and hrs >= SLOW_DAYS * 24 and float(r0.get("sizeleft") or 0) > 0:
                why = f"still downloading after {int(hrs / 24)} days"
            if not why:
                continue
            try:
                keep = config.seed_protected(r0.get("indexer"))
                http_pool.arr_req(arr, "DELETE", f"/api/v3/queue/{int(r0['id'])}?removeFromClient={'false' if keep else 'true'}&blocklist=true&skipRedownload=true",
                                  timeout=60)   # what is missing is searched below; Sonarr itself would fetch a spare pack of a complete season again
                if arr == "sonarr":
                    missing = sorted({int(r["episodeId"]) for r in rows if r.get("episodeId") and not (r.get("episode") or {}).get("hasFile")
                                      and (r.get("episode") or {}).get("monitored", True)})
                    if missing:
                        http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": missing}, timeout=60)
                else:
                    m = r0.get("movie") or {}
                    missing = [int(r0["movieId"])] if r0.get("movieId") and not m.get("hasFile") and m.get("monitored", True) else []
                    if missing:
                        http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={"name": "MoviesSearch", "movieIds": missing}, timeout=60)
                decided.append(r0.get("title"))
                config.diag_log("QUEUE_DECIDE", f"{arr.title()}: removed and blocklisted '{r0.get('title')}': {why}"
                                                + (f"; searching again for {len(missing)} missing item(s)" if missing else ""))
            except Exception as ex:
                print(f"[WARN] Queue decide: {r0.get('title')}: {ex}")
    return len(decided)


def resolve_film_duplicates(dry=False):
    """A film kept twice, as a Sonarr special and in Radarr (different copies): films live in Radarr, so Sonarr's copy is
    removed and its special unmonitored, but only when Radarr's copy scores at least as high on your custom formats
    and isn't a lower resolution. Part of Auto-Guard (off = nothing deleted). -> [(label, verdict)]"""
    if not (config.ANIME_SONARR_URL and config.ANIME_RADARR_URL) or (not dry and db.get_setting("guard_auto", "false").lower() != "true"):
        return []
    rad = {m["title"]: m for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []}
    out = []
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        if not any(x.get("seasonNumber") == 0 and (x.get("statistics") or {}).get("episodeFileCount") for x in s.get("seasons") or []):
            continue
        for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}&seasonNumber=0", timeout=60) or []:
            if not e.get("hasFile"):
                continue
            t = _special_in_radarr(e, s.get("title"))
            m = rad.get(t) if t else None
            if not m or not m.get("hasFile"):
                continue
            ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(e['episodeFileId'])}", timeout=30) or {}
            mfs = http_pool.arr_req("radarr", "GET", f"/api/v3/moviefile?movieId={int(m['id'])}", timeout=30) or []
            if not ef or not mfs:
                continue
            if audit.users_own_file("sonarr", int(ef["id"])):
                continue   # one of your own files: only you delete it
            mf = mfs[0]
            s_cf, r_cf = int(ef.get("customFormatScore") or 0), int(mf.get("customFormatScore") or 0)
            s_res = int(((ef.get("quality") or {}).get("quality") or {}).get("resolution") or 0)
            r_res = int(((mf.get("quality") or {}).get("quality") or {}).get("resolution") or 0)
            label = f"{s.get('title')} S00E{int(e['episodeNumber']):02d} '{e.get('title')}' vs Radarr '{t}'"
            s_min, r_min = _file_minutes(ef), _file_minutes(mf)
            if not s_min or not r_min or abs(s_min - r_min) > max(3, 0.05 * r_min):
                out.append((label, f"both kept: not the same length ({s_min:.0f} and {r_min:.0f} min), so perhaps not the same film"))
                continue   # a name alone never deletes a file
            if r_cf >= s_cf and r_res >= s_res:
                out.append((label, f"Radarr keeps it (score {r_cf} vs {s_cf}, {r_res}p vs {s_res}p)"))
                if not dry:
                    arrs.monitor([int(e["id"])], False)
                    audit._record_delete("sonarr", int(ef["id"]), None, f"{label}: Radarr's copy is at least as good")
                    audit.guard_delete("sonarr", int(ef['id']))
                    http_pool.arr_req("sonarr", "DELETE", f"/api/v3/episodefile/{int(ef['id'])}", timeout=60)
                    config.diag_log("FILMS", f"{label}: removed Sonarr's copy, Radarr's is at least as good (score {r_cf} vs {s_cf}, {r_res}p vs {s_res}p)")
            else:
                out.append((label, f"both kept: Sonarr's copy scores higher ({s_cf} vs {r_cf}, {s_res}p vs {r_res}p)"))
    return out


def resolve_series_duplicates(dry=False):
    """A downloaded special that is an episode of its own Sonarr series, which has it ('Grisaia: Phantom Trigger - 03.
    Stargazer' as The Fruit of Grisaia S00E16): Shoko says both files are the same episode (an open 'dup_same' finding)
    and the special's title names that series. The special's copy goes when the other isn't a lower resolution, and the
    special is unmonitored. Never one of your own files. Part of Auto-Guard. -> [(label, verdict)]"""
    if not config.ANIME_SONARR_URL or (not dry and db.get_setting("guard_auto", "false").lower() != "true"):
        return []
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT audit_key, arr_file_id, actual_label FROM arr_audits WHERE stage='dup_same' AND status='open' AND arr_type='sonarr'")]
    out = []
    height = lambda t: max([int(x) for x in _re.findall(r"(2160|1080|720|576|480)p", t or "")] or [0])
    for r in rows:
        try:
            fid = int(r["arr_file_id"])
            f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=30) or {}
            if not f or int(f.get("seasonNumber") or 0) != 0 or audit.users_own_file("sonarr", fid):
                continue
            eps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(f['seriesId'])}&seasonNumber=0", timeout=60) or [] if int(e.get("episodeFileId") or 0) == fid]
            if len(eps) != 1:
                continue
            show = (http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(f['seriesId'])}", timeout=30) or {}).get("title") or ""
            other = _special_in_other_series(eps[0], int(f["seriesId"]), show)
            kept = str(r["actual_label"] or "").split("||")[0]
            if not other or _re.sub(r"[^a-z0-9]", "", other.lower()) not in _re.sub(r"[^a-z0-9]", "", kept.lower()):
                continue   # the copy that stays has to be that series' own file
            label = f"{show} S00E{int(eps[0]['episodeNumber']):02d} '{eps[0].get('title')}' vs '{other}'"
            if height(kept) < height(f.get("relativePath")) or not height(kept):
                out.append((label, "both kept: the special's copy has the higher resolution"))
                continue
            out.append((label, f"{other} keeps it"))
            if not dry:
                arrs.monitor([int(eps[0]["id"])], False)
                audit._record_delete("sonarr", fid, None, f"{label}: the same episode of its own series")
                audit.guard_delete("sonarr", fid)
                http_pool.arr_req("sonarr", "DELETE", f"/api/v3/episodefile/{fid}", timeout=120)
                with db.db_conn() as c:
                    c.execute("UPDATE arr_audits SET status='deleted', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (r["audit_key"],))
                config.diag_log("SPECIALS", f"{label}: removed the special's copy")
        except Exception as ex:
            print(f"[WARN] Series duplicates: {str(ex)[:120]}")
    return out


def _file_minutes(f):
    try:
        p = [float(x) for x in str(((f or {}).get("mediaInfo") or {}).get("runTime") or "").split(":")]
        return sum(v * 60 ** (len(p) - 1 - i) for i, v in enumerate(p)) / 60
    except Exception:
        return 0.0


def _episode_slot_of(name, sonarr_all, slots_of):
    """The one empty Sonarr special a file named 'Show.S01E04.The.Cross-Shaped.Wound.1080p...' holds, by the show's name
    and the episode title behind the number. slots_of(series) -> its episodes. -> (series, episode) or None"""
    from . import adopt
    m = _re.search(r"S\d{1,2}E\d{1,3}[ ._-]+(.+?)[ ._-]+(?:\d{3,4}p|BluRay|BD|WEB|DVD|REMUX)", name or "", _re.I)
    if not m:
        return None
    title = _re.sub(r"[._]", " ", m.group(1)).strip()
    hits = []
    for x in [x for g in adopt._show_groups(_re.sub(r"[._]", " ", name), "", set(), sonarr_all) for x in g]:
        sp = [e for e in slots_of(x) if int(e.get("seasonNumber") or 0) == 0 and not e.get("hasFile")]
        got = adopt._slot_by_evidence("x.mkv", [("Episode", 0, title, "")], 0, x.get("title"), sp)
        if got and len(got) == 1:
            hits.append((x, got[0]))
    return hits[0] if len(hits) == 1 else None


def resolve_short_films(dry=False):
    """A film the Hunter fetched that is far too short: Radarr takes the largest file of a release, and 'Rurouni Kenshin:
    Trust & Betrayal' (117 min) was a pack of the 4 OVA episodes, so one 29-minute act became the film. The file moves to
    its own empty Sonarr special when its name says which; otherwise it is deleted. The release is marked as failed, so
    the film is looked for again. Only the Hunter's own downloads. Part of Auto-Guard. -> [(label, verdict)]"""
    if not config.ANIME_RADARR_URL or (not dry and db.get_setting("guard_auto", "false").lower() != "true"):
        return []
    with db.db_conn() as c:
        sent = {r[0] for r in c.execute("SELECT item_key FROM hunt_log WHERE item_key LIKE 'radarr:movie:%' AND pushed_at > ?", (int(time.time()) - 30 * _DAY,))}
    out = []
    for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []:
        f, rt = m.get("movieFile") or {}, int(m.get("runtime") or 0)
        mins = _file_minutes(f)
        if f"radarr:movie:{m['id']}" not in sent or rt < 40 or not mins or mins >= 0.65 * rt:
            continue
        try:
            if audit.users_own_file("radarr", int(f["id"])):
                continue
            hist = http_pool.arr_req("radarr", "GET", f"/api/v3/history/movie?movieId={int(m['id'])}", timeout=30) or []
            imp = next((h for h in hist if h.get("eventType") == "downloadFolderImported"), None)
            grab = next((h for h in hist if h.get("eventType") == "grabbed" and imp and h.get("downloadId") == imp.get("downloadId")), None)
            if not imp or not grab:
                continue
            name = os.path.basename(str((imp.get("data") or {}).get("droppedPath") or imp.get("sourceTitle") or ""))
            sonarr_all = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or [] if config.ANIME_SONARR_URL else []
            slot = _episode_slot_of(name, sonarr_all, lambda x: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(x['id'])}", timeout=60) or [])
            where = f"{slot[0]['title']} S00E{int(slot[1]['episodeNumber']):02d} '{slot[1].get('title')}'" if slot else None
            label = f"{m.get('title')} ({mins:.0f} of {rt} min): {name[:90]}"
            if not slot and not _re.search(r"S\d{1,2}[ ._]?E\d{1,3}|\b(?:E|EP|Episode|Act|Part|OVA)[ ._-]?\d{1,2}\b|\s-\s\d{1,2}(?:v\d)?\b|\b(?:sample|trailer|extras?|bonus)\b", name, _re.I):
                out.append((label, "kept: only its length says it isn't the film, and TMDB's length can be wrong"))
                continue
            out.append((label, f"moves to {where}" if where else "deleted"))
            if dry:
                continue
            gone = lambda: audit._record_delete("radarr", int(f["id"]), None, f"{label}: not the film" + (f", moved to {where}" if where else ""))
            if slot:
                from . import adopt
                stage = os.path.join("/anime", "_adopt")
                os.makedirs(stage, exist_ok=True)
                dst = os.path.join(stage, name if name.lower().endswith(_VIDEO) else name + ".mkv")
                if os.path.exists(dst):
                    out[-1] = (label, "waits: a file of that name is still in /anime/_adopt")
                    continue
                gone()
                shutil.move(f["path"], dst)
                adopt._media_owner(stage, dst)   # Sonarr moves it out as the media user
                http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "ManualImport", "importMode": "move", "files": [{
                    "path": dst, "seriesId": int(slot[0]["id"]), "episodeIds": [int(slot[1]["id"])], "quality": _sonarr_quality(f),
                    "languages": f.get("languages") or [], "releaseGroup": f.get("releaseGroup") or "", "indexerFlags": 0}]}, timeout=60)
                http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={"name": "RefreshMovie", "movieIds": [int(m["id"])]}, timeout=60)
            else:
                gone()
                audit.guard_delete("radarr", int(f['id']))
                http_pool.arr_req("radarr", "DELETE", f"/api/v3/moviefile/{int(f['id'])}", timeout=120)
            # blocklisted last: a move or delete that failed is tried again without marking the release over and over
            http_pool.arr_req("radarr", "POST", f"/api/v3/history/failed/{int(grab['id'])}", payload={}, timeout=60)
            config.diag_log("FILMS", f"{label}: {out[-1][1]}")
        except Exception as ex:
            print(f"[WARN] Short film {m.get('title')}: {str(ex)[:140]}")
    return out


def fix_disc_quality(dry=False):
    """Radarr reads '(BD 1080p HEVC FLAC)' as a raw disc (BR-DISK: Kinmoza! Pretty Days, a 1 GB mkv), a quality of its own
    that upgrades never replace. A single video file is never a disc: it becomes Bluray of its size. -> [title]"""
    if not config.ANIME_RADARR_URL:
        return []
    out, defs = [], None
    for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []:
        f = m.get("movieFile") or {}
        q = (f.get("quality") or {}).get("quality") or {}
        if q.get("name") != "BR-DISK" or not str(f.get("relativePath") or "").lower().endswith((".mkv", ".mp4", ".avi")):
            continue
        want = f"Bluray-{int(q.get('resolution') or 1080)}p"
        defs = defs or {(d.get("quality") or {}).get("name"): d["quality"] for d in http_pool.arr_req("radarr", "GET", "/api/v3/qualitydefinition", timeout=30) or []}
        if want not in defs:
            continue
        out.append(m.get("title"))
        if not dry:
            http_pool.arr_req("radarr", "PUT", "/api/v3/moviefile/editor", payload={"movieFileIds": [int(f["id"])], "quality": dict(f["quality"], quality=defs[want])}, timeout=60)
            config.diag_log("FILMS", f"{m.get('title')}: quality BR-DISK corrected to {want}")
    return out


def _radarr_quality(q):
    """Sonarr's quality in Radarr's terms: the names differ for remuxes and the source for web ('web' is Radarr's 'webdl'),
    and Radarr refuses the whole import otherwise (Air: The Motion Picture, HTTP 500)."""
    name = str(((q or {}).get("quality") or {}).get("name") or "")
    want = {"Bluray-1080p Remux": "Remux-1080p", "Bluray-2160p Remux": "Remux-2160p"}.get(name, name)
    d = next((x["quality"] for x in http_pool.arr_req("radarr", "GET", "/api/v3/qualitydefinition", timeout=30) or [] if (x.get("quality") or {}).get("name") == want), None)
    return {"quality": d or {"id": 2, "name": "DVD"}, "revision": (q or {}).get("revision") or {"version": 1, "real": 0, "isRepack": False}}


def _sonarr_quality(f):
    """Radarr's quality of a file in Sonarr's terms (their ids differ: Radarr's Remux-1080p is Sonarr's Bluray-1080p Remux)."""
    name = str((((f or {}).get("quality") or {}).get("quality") or {}).get("name") or "")
    want = {"Remux-1080p": "Bluray-1080p Remux", "Remux-2160p": "Bluray-2160p Remux"}.get(name, name)
    d = next((x["quality"] for x in http_pool.arr_req("sonarr", "GET", "/api/v3/qualitydefinition", timeout=30) or [] if (x.get("quality") or {}).get("name") == want), None)
    return {"quality": d or {"id": 9, "name": "HDTV-1080p"}, "revision": {"version": 1, "real": 0, "isRepack": False}}


def _film_is_a_series(m):
    """TMDB lists a short OVA as one film ('Aria the Avvenire', 63 min) that TVDB has as a series of its own, complete in
    Sonarr (3 episodes): its releases are several files Radarr never imports. Same name and the same total length; a film
    named like its long TV show (Future Boy Conan) isn't one. -> that series' title or None"""
    key = lambda t: _re.sub(r"[^a-z0-9]", "", str(t or "").lower())
    rt = int(m.get("runtime") or 0)
    if not rt or len(key(m.get("title"))) < 6:
        return None
    try:
        for x in config.ttl_cached("sonarr_series_list", 600, lambda: http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []):
            if key(x.get("title")) != key(m.get("title")):
                continue
            eps = [e for e in config.ttl_cached(f"sonarr_eps:{x['id']}", 3600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(x['id'])}", timeout=60) or [])
                   if int(e.get("seasonNumber") or 0) > 0]
            total = sum(int(e.get("runtime") or 0) for e in eps)
            if 2 <= len(eps) <= 8 and all(e.get("hasFile") for e in eps) and abs(total - rt) <= 0.35 * rt:
                return x.get("title")
    except Exception:
        return None
    return None


def resolve_cross_app_duplicates():
    """The same file (same hash) in Radarr's movie folder and as a Sonarr special: Sonarr's copy is removed and its
    special unmonitored, so the film lives once, in Radarr. Byte-identical, so nothing is lost. -> removed"""
    if not (config.ANIME_SONARR_URL and config.ANIME_RADARR_URL):
        return 0
    data = http_pool.shoko_req("GET", "/api/v3/File?include_only=Duplicates&pageSize=200", timeout=60) or {}
    files = data.get("List", data) if isinstance(data, dict) else data
    removed = 0
    series = None
    for f in files or []:
        locs = f.get("Locations") or []
        movie = [l for l in locs if _re.search(r"\[(?:imdbid|tmdbid)-", l.get("RelativePath") or "", _re.I)]
        show = [l for l in locs if _re.search(r"\bS00E\d+\b", (l.get("RelativePath") or "").rsplit("/", 1)[-1])]
        if not movie or len(show) != 1:
            continue
        rel = show[0]["RelativePath"].strip("/")
        if series is None:
            series = {x["path"].rstrip("/").rsplit("/", 1)[-1]: x for x in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []}
        s = series.get(rel.split("/", 1)[0])
        if not s:
            continue
        ef = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(s['id'])}", timeout=60) or []
              if (e.get("path") or "").endswith(rel.rsplit("/", 1)[-1]) and int(e.get("size") or 0) == int(f.get("Size") or -1)]
        if len(ef) != 1 or audit.users_own_file("sonarr", int(ef[0]["id"])):
            continue
        eps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}&seasonNumber=0", timeout=60) or []
               if e.get("episodeFileId") == ef[0]["id"]]
        if eps:
            arrs.monitor([e["id"] for e in eps], False)
        audit._record_delete("sonarr", int(ef[0]["id"]), None, "the same file as Radarr's")
        audit.guard_delete("sonarr", int(ef[0]['id']))
        http_pool.arr_req("sonarr", "DELETE", f"/api/v3/episodefile/{int(ef[0]['id'])}", timeout=60)
        config.diag_log("DUPLICATES", f"'{rel.rsplit('/', 1)[-1]}' was the same file as Radarr's "
                                      f"'{movie[0]['RelativePath'].strip('/').split('/', 1)[0]}': removed Sonarr's copy and unmonitored its special")
        removed += 1
    return removed


def _note_radarr_duplicate(ep_id, radarr_title, rel_title):
    """A special Sonarr grabbed that Radarr already has: unmonitor it in Sonarr (so it isn't grabbed again) and say so.
    The blocked download is left in the queue for you to remove."""
    try:
        ep = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(ep_id)}", timeout=30) or {}
        if ep.get("monitored") and not ep.get("hasFile"):
            arrs.monitor([int(ep_id)], False)
            config.diag_log("SPECIALS", f"Unmonitored Sonarr's copy of '{radarr_title}' (Radarr has it); the download '{rel_title}' is "
                                        f"left blocked in Sonarr's queue for you to remove")
    except Exception as ex:
        print(f"[WARN] Specials: could not unmonitor {ep_id}: {ex}")


def _film_download_to_radarr(x, dl, ep, title):
    """-> True when the download was a film for a Sonarr special and went to Radarr instead."""
    try:
        show = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(x['seriesId'])}", timeout=30) or {}
        film = _film_for_special(show, ep)
        if not film or _radarr_has_tmdb(film["tmdb"]):
            return False
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={int(x['seriesId'])}"
                                  "&filterExistingFiles=false", timeout=60) or []
        vids = sorted((i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)
                       and not _RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(i.get("path") or "")))[0])),
                      key=lambda i: -int(i.get("size") or 0))
        if not vids or (len(vids) > 1 and int(vids[1].get("size") or 0) > 0.3 * int(vids[0].get("size") or 1)):
            return False   # one main file only: a pack of several films is left for review
        _add_to_radarr(film, search=False)
        mv = next((m for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or [] if int(m.get("tmdbId") or 0) == int(film["tmdb"])), None)
        if not mv:
            return False
        v = vids[0]
        torrent = str(x.get("protocol") or "").lower() == "torrent"
        qual = v.get("quality") if ((v.get("quality") or {}).get("quality") or {}).get("id") else x.get("quality")
        qual = _radarr_quality(qual)
        http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={
            "name": "ManualImport", "importMode": "copy" if torrent else "move",
            "files": [{"path": v["path"], "movieId": int(mv["id"]), "quality": qual, "languages": v.get("languages") or x.get("languages") or [],
                       "releaseGroup": v.get("releaseGroup") or "", "indexerFlags": 0}]}, timeout=60)
        if ep.get("monitored"):
            arrs.monitor([int(ep["id"])], False)
        # the files are Radarr's now: Sonarr's entry goes, the download client keeps them (seeding / Radarr's move)
        try:
            http_pool.arr_req("sonarr", "DELETE", f"/api/v3/queue/{int(x['id'])}?removeFromClient=false&blocklist=false", timeout=60)
        except Exception:
            pass
        config.diag_log("QUEUE_DECIDE", f"'{title}' is the film '{mv.get('title')}' ({mv.get('year')}): added to Radarr and imported there; "
                                        f"Sonarr's S00E{int(ep.get('episodeNumber') or 0):02d} unmonitored")
        return True
    except Exception as ex:
        print(f"[WARN] Film-to-Radarr for '{title}' failed: {ex}")
        return False


def _a_regular_file(v, ep, sid):
    """This file of the download is a regular episode by number and title. -> bool"""
    name = os.path.basename(str(v.get("path") or ""))
    if int(ep.get("seasonNumber") or 0) != 0 or not _re.search(r"S\d{1,2}[\s._]?E\d", name, _re.I):
        return False
    eps = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])
    return bool(audit.names_regular_episode(name, ep.get("title"), eps))


def _sent_for(dl, pushed):
    """Sonarr shows a torrent by the name inside it ('[AEOG][1080p][OAV] Ajin Demi-Human 3'), which isn't the name the
    Hunter sent ('Ajin Part 2 OVA - Satou: Zero' for S00E03). Sonarr's grab record has the sent name and the episode.
    -> {the Hunter's key of that one special} or an empty set"""
    try:
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(dl))}&eventType=1&includeEpisode=true&pageSize=50", timeout=30) or {}
    except Exception:
        return set()
    recs = [r for r in (h.get("records") if isinstance(h, dict) else h) or [] if r.get("episodeId")]
    if len({int(r["episodeId"]) for r in recs}) != 1 or int((recs[0].get("episode") or {}).get("seasonNumber") or 0) != 0:
        return set()
    key = f"sonarr:ep:{int(recs[0]['episodeId'])}"
    names = {parser.norm_title(r.get("sourceTitle") or "") for r in recs}
    return {key} if any(r["item_key"] == key and parser.norm_title(arrs.sent_names(r["pushed_title"])[0]) in names for r in pushed) else set()


def fix_blocked_imports():
    """Specials are released under their own title (a film's name, not S00E07), so Sonarr can grab one for the right
    special yet refuse to import it: 'Unable to parse file' / 'Invalid season or episode'. The episode it was grabbed
    for is known — the hunter's own record, or Sonarr's queue entry for a single special — so the download's main video
    file is imported to exactly that episode. One episode, one main video file only; Shoko's hash audit still checks
    the content afterwards. -> number of downloads imported"""
    if not config.ANIME_SONARR_URL:
        return 0
    _ensure_table()
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000&includeEpisode=true&includeUnknownSeriesItems=true", timeout=60) or {}
    recs = q.get("records") or []
    by_dl = {}
    for x in recs:
        by_dl.setdefault(x.get("downloadId") or "", []).append(x)
    with db.db_conn() as c:
        pushed = [dict(r) for r in c.execute("SELECT item_key, pushed_title FROM hunt_log WHERE pushed_title IS NOT NULL AND item_key LIKE 'sonarr:ep:%' "
                                             "AND pushed_at > ?", (int(time.time()) - 30 * _DAY,))]
    done, handled = 0, set()
    for x in recs:
        dl = x.get("downloadId") or ""
        if dl in handled or x.get("trackedDownloadState") not in ("importBlocked", "importPending"):
            continue
        msgs = " ".join(" ".join(m.get("messages") or []) for m in x.get("statusMessages") or []).lower()
        if not any(k in msgs for k in ("invalid season or episode", "unable to parse", "unknown", "was not found in the grabbed release")):
            continue
        handled.add(dl)
        title = x.get("title") or ""
        if ova.grab_for(title, dl):
            continue   # imported by its number in the special's own anime (ova.import_grabs)
        want = parser.norm_title(title)
        # Sonarr tidies the title it shows (':' becomes ' -'), so compare normalised names
        ep_keys = {r["item_key"] for r in pushed if parser.norm_title(arrs.sent_names(r["pushed_title"])[0]) == want}
        if not ep_keys:
            ep_keys = _sent_for(dl, pushed)
        if len(ep_keys) == 1:
            ep_id = int(next(iter(ep_keys)).rsplit(":", 1)[1])
        else:
            rows = by_dl.get(dl) or []
            eps = {int(r["episodeId"]) for r in rows if r.get("episodeId")}
            if not eps and not x.get("seriesId"):
                # Sonarr can't read the name at all ('unknown series'): its grab record still says what it was for
                g = _grab_record(dl)
                if not g:
                    continue
                x = dict(x, seriesId=g["seriesId"])
                if not (((x.get("quality") or {}).get("quality") or {}).get("id")):
                    x["quality"], x["languages"] = g.get("quality"), x.get("languages") or g.get("languages")
                eps = {int(g["episodeId"])}
                rows = [{"episode": g.get("episode") or {}}]
            if len(eps) != 1 or (rows[0].get("episode") or {}).get("seasonNumber") != 0:
                continue   # several episodes, or a regular episode: Sonarr's own parsing has to decide
            # Sonarr's own pick for a special can be the wrong special ('The Enchanted Parade' grabbed for the
            # S00E01 OVA): the release has to name that special, and no other special better
            ep_id = _verify_special(int(x["seriesId"]), next(iter(eps)), title)
            if not ep_id:
                print(f"[IMPORT] Left for review: '{title}' doesn't clearly name the special Sonarr grabbed it for")
                continue
        ep = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(ep_id)}", timeout=30) or {}
        if not x.get("seriesId"):
            x = dict(x, seriesId=ep.get("seriesId"))
        if not x.get("seriesId"):
            continue
        if ep.get("hasFile") and int(ep.get("seasonNumber") or 0) == 0 and (_same_release_imported(x) or _special_file_from_same_release(ep, x)):
            # 'Big Order S01+OVA' grabbed again for the OVA it already delivered: only a second copy
            if _remove_queue(x, blocklist=False, why="a second copy of a release already imported for this special"):
                done += 1
            continue
        if int(ep.get("seasonNumber") or 0) == 0:
            show = (http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(x['seriesId'])}", timeout=30) or {}).get("title") or ""
            in_radarr = _special_in_radarr(ep, show)
            if in_radarr:
                # a film Radarr already has: importing it into Sonarr too would only duplicate it
                print(f"[IMPORT] Not imported: '{title}' is '{in_radarr}', which Radarr already has")
                _note_radarr_duplicate(int(ep_id), in_radarr, title)
                _remove_queue(x, blocklist=False, why=f"'{in_radarr}' is already in Radarr")
                continue
            # A theatrical film Radarr doesn't have yet (City Hunter S00E07 'Shinjuku Private Eyes', 2019): films
            # belong in Radarr, so it is added there and this download is imported into it instead of Sonarr
            if _film_download_to_radarr(x, dl, ep, title):
                done += 1
                continue
        try:
            items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={int(x['seriesId'])}&filterExistingFiles=false", timeout=60) or []
        except Exception as ex:
            print(f"[WARN] Import fix: manual import list failed for {title}: {ex}")
            continue
        vids = sorted((i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)), key=lambda i: -int(i.get("size") or 0))
        if not vids:
            continue
        mains = [v for v in vids if int(v.get("size") or 0) > 0.3 * int(vids[0].get("size") or 1)]
        if len(mains) > 1 and int(ep.get("seasonNumber") or 0) == 0 and not ep.get("hasFile"):
            # a season pack grabbed for its OVA ('Big Order S01+OVA'): the one file Sonarr can't place to a regular
            # episode and whose own name says it is that special ('S01OVA.mkv') is it
            # the show's own words name no special ('Pandora in the Crimson Shell: Ghost Urn')
            sp_words = {w for w in parser.norm_title(ep.get("title") or "").split() if len(w) >= 3 and w not in parser.norm_title(show).split()} | {"ova", "oad", "special", "sp"}
            named = [v for v in mains if not v.get("episodes") and not _a_regular_file(v, ep, int(x["seriesId"])) and not _RE_EXTRA_FILE.search(os.path.basename(str(v.get("path") or "")))
                     and (set(parser.norm_title(_re.sub(r"(?i)(S\d{1,2})(OVA|OAD|SP)", r"\1 \2",
                                                          os.path.splitext(os.path.basename(str(v.get("path") or "")))[0])).split()) & sp_words)]
            if len(named) == 1:
                mains = named
        if len(mains) >= 3 and int(ep.get("seasonNumber") or 0) == 0 and int(ep.get("runtime") or 0) >= 60:
            # A film-length special (Demon Slayer S00E15 'Hashira Geiko-hen', the 103-min compilation) grabbed as the TV
            # season of the same name: the files are numbered regular episodes, so this is the season, not the special
            numbered = [v for v in mains if _re.search(r"(?i)(?:^|[\s._\-\[(])(?:S\d{1,2}E\d{1,3}|E?\d{1,3})(?=[\s._\-\])]|$)",
                                                        os.path.splitext(os.path.basename(str(v.get("path") or "")))[0][:12])
                        and not _re.search(r"(?i)\b(part|pt|vol|cd|disc)\b", os.path.basename(str(v.get("path") or "")))]
            if len(numbered) >= 3 and len(numbered) * 2 >= len(mains):
                if _remove_queue(x, blocklist=True, why=f"it is the TV season ({len(numbered)} numbered episodes), not the {int(ep.get('runtime'))}-min special '{ep.get('title')}'"):
                    done += 1
                continue
        if len(mains) > 1 and int(ep.get("seasonNumber") or 0) == 0:
            each = _specials_file_by_file(mains, int(x["seriesId"]), ep)
            if each:
                q0 = lambda v: v.get("quality") if ((v.get("quality") or {}).get("quality") or {}).get("id") else x.get("quality")
                files = [{"path": v["path"], "seriesId": int(x["seriesId"]), "episodeIds": [i], "quality": q0(v), "languages": v.get("languages") or x.get("languages") or [],
                          "releaseGroup": v.get("releaseGroup") or "", "downloadId": dl, "indexerFlags": 0} for v, i in each]
                arrs.manual_import("sonarr", files)
                config.diag_log("IMPORT", f"Imported {len(files)} specials of '{title}' file by file")
                done += 1
                continue
        if len(mains) > 1:
            if int(ep.get("seasonNumber") or 0) == 0 and len(mains) <= 6 and not ep.get("hasFile"):
                # one special (a film) delivered as several parts: Sonarr keeps a special as one file, so these
                # can never be imported; replaced now with a search for a single-file release
                if _remove_queue(x, blocklist=True, why=f"the special is one file, this release splits it into {len(mains)} parts"):
                    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": [int(ep_id)]}, timeout=60)
                    done += 1
            continue   # several main files: a pack, not one episode
        v = mains[0]
        if _a_regular_file(v, ep, int(x["seriesId"])):
            continue   # the file says it is a regular episode, by number and title
        if _RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(v.get("path") or "")))[0]) and not _numbered_pv_special(v.get("path"), ep):
            continue   # an opening/ending video or preview is never the special
        # an unparsable name gives no quality, and Sonarr's renamer crashes without one: use the grabbed release's
        quality = v.get("quality") if ((v.get("quality") or {}).get("quality") or {}).get("id") else x.get("quality")
        if not ((quality or {}).get("quality") or {}).get("id"):
            quality = _quality_by_size(f"{v.get('path')} {title}")   # '[Doremi].Love.Live!.PV05...[1280x720]' stayed in the queue
        if not ((quality or {}).get("quality") or {}).get("id"):
            quality = _quality_of_file(dl, v.get("path"))
        if not ((quality or {}).get("quality") or {}).get("id"):
            if int(ep.get("seasonNumber") or 0) != 0 or ep.get("hasFile"):
                continue
            # nothing names a quality ('[SMC] Sailor Moon SuperS Memorial (LD.H264.AAC)', a LaserDisc): the lowest, so any better copy replaces it
            quality = {"quality": {"id": 1, "name": "SDTV"}, "revision": {"version": 1, "real": 0, "isRepack": False}}
        files = [{"path": v["path"], "seriesId": int(x["seriesId"]), "episodeIds": [ep_id], "quality": quality,
                  "languages": v.get("languages") or x.get("languages") or [], "releaseGroup": v.get("releaseGroup") or "",
                  "downloadId": dl, "indexerFlags": 0}]
        arrs.manual_import("sonarr", files)
        config.diag_log("IMPORT", f"Imported {os.path.basename(v['path'])} to the episode it was grabbed for ({title})")
        done += 1
    return done


def _quality_of_file(dl, path):
    """Sonarr reads the quality off the video itself, but only when it lists a download without being told the series
    ('Sora no Method - OVA2 - One More Wish' waited 14 hours for one). -> quality or None"""
    try:
        for i in http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&filterExistingFiles=false", timeout=60) or []:
            if i.get("path") == path and ((i.get("quality") or {}).get("quality") or {}).get("id"):
                return i["quality"]
    except Exception as ex:
        print(f"[WARN] Import fix: no quality for {os.path.basename(str(path or ''))}: {str(ex)[:120]}")
    return None


def _numbered_pv_special(path, ep):
    """'[Doremi].Love.Live!.PV05.Wonderful.Rush' is the special 'Wonderful Rush' itself, not a trailer: a numbered PV whose
    name carries the special's whole title (2+ words). -> bool"""
    norm = lambda t: parser.norm_title(_re.sub(r"[._]", " ", str(t or ""))).split()
    name, want = norm(os.path.basename(str(path or ""))), norm(ep.get("title"))
    return len(want) >= 2 and any(_re.fullmatch(r"pv\d+", w) for w in name) and " ".join(want) in " ".join(name)


def _quality_by_size(name):
    """A Sonarr quality for a name that carries only a resolution ('[1280x720]', '1080p'): the TV one of that size. -> dict or None"""
    m = _re.search(r"\d{3,4}\s?[x×]\s?(1080|720|576|480)\b|\b(1080|720|576|480)p", name or "", _re.I)
    q = {"1080": (9, "HDTV-1080p"), "720": (4, "HDTV-720p"), "576": (2, "DVD"), "480": (1, "SDTV")}.get(m and (m.group(1) or m.group(2)))
    return {"quality": {"id": q[0], "name": q[1]}, "revision": {"version": 1, "real": 0, "isRepack": False}} if q else None


def _specials_file_by_file(mains, sid, ep):
    """A release of several specials ('Thus Spoke Kishibe Rohan', 4 OVAs that TVDB lists one by one) was grabbed for one of
    them and thrown away as 'split into 4 parts'. When the wanted special is one of its files by title, that file and
    every other one that names an empty special goes in. -> [(file, episode id)] or []"""
    from . import adopt
    sps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=30) or [] if e.get("seasonNumber") == 0]
    out, used = [], set()
    generic = {"the", "and", "part", "episode", "special", "ova", "with", "from"}
    for v in mains:
        text = set(adopt._clean_name(os.path.basename(str(v.get("path") or ""))).split())
        hits = []
        for e in sps:
            t = adopt._norm(e.get("title"))
            own = {w for w in (adopt._norm(str(e.get("title")).rsplit(":", 1)[-1]) if ":" in str(e.get("title")) else t).split() if len(w) >= 3} - generic
            if own and own <= text and (len(own) >= 2 or len(set(t.split()) & text) >= 3):
                hits.append(e)
        if len(hits) == 1 and not hits[0].get("hasFile") and hits[0]["id"] not in used:
            used.add(hits[0]["id"])
            out.append((v, int(hits[0]["id"])))
    return out if int(ep.get("id") or 0) in used else []


_RE_RADARR_FIXABLE = _re.compile(r"matched to movie by id|manual import required|unable to parse|unknown movie|not found in the grabbed release", _re.I)


def _small_numbers(text):
    """Instalment-like numbers in a title or file name: tags in brackets, years, resolutions and codecs left out."""
    t = _re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text or "")
    t = _re.sub(r"(?<=[A-Za-z])\.(?=\d{1,2}\.(?:[A-Za-z]|(?:19|20)\d\d\b))|(?<=[A-Za-z]\.\d)\.(?=[A-Za-z]|(?:19|20)\d\d\b)|(?<=[A-Za-z]\.\d\d)\.(?=[A-Za-z]|(?:19|20)\d\d\b)", " ", t)   # 'Movie.2.The'
    t = _re.sub(r"(?i)\b(?:\d{3,4}p|[xh][ ._]?26[45]|hi10p?|10[ ._-]?bit|8[ ._-]?bit|aac|flac|ac3|dts|ddp?|opus|truehd)[\d.]*\b", " ", t)
    t = _re.sub(r"\b(?:19|20)\d\d\b", " ", t)
    return {int(n) for n in _re.findall(r"(?<![\d.])(\d{1,2})(?![\d.])", t) if 0 < int(n) < 60}


def _radarr_names_for(m):
    names = [m.get("title") or "", m.get("originalTitle") or ""] + [a.get("title") or "" for a in m.get("alternateTitles") or []]
    return [n for n in dict.fromkeys(names) if n]


def _names_cover(rel, names):
    """Share of a movie's distinctive title words found in a release/file name, best over the movie's names."""
    df = audit._title_df()
    rel_tok = _stem_tokens(rel)
    best = 0.0
    for n in names:
        nt = _stem_tokens(n)
        if nt:
            w = {t: audit._word_weight(t, df) for t in nt}
            best = max(best, sum(w[t] for t in nt if t in rel_tok) / (sum(w.values()) or 1))
    return best


def _radarr_file_fits(fname, m):
    """A file is this movie when it names it and any instalment number in the movie's title is in the file's name."""
    if _names_cover(fname, _radarr_names_for(m)) < 0.6:
        return False
    want = _small_numbers(m.get("title") or "")
    return not want or bool(want & _small_numbers(fname))


def _radarr_folder_empty(rec):
    """Radarr sees no files at the download's output path (checked by path, not just by download id)."""
    try:
        folder = str(rec.get("outputPath") or "")
        if not folder:
            return False
        items = http_pool.arr_req("radarr", "GET", f"/api/v3/manualimport?folder={urllib.parse.quote(folder)}&filterExistingFiles=false", timeout=120) or []
        return not any(str(i.get("path") or "").lower().endswith(_VIDEO) for i in items)
    except Exception:
        return False


def _radarr_remove_queue(rec, blocklist, why):
    try:
        keep = config.seed_protected(rec.get("indexer"))
        http_pool.arr_req("radarr", "DELETE", f"/api/v3/queue/{int(rec['id'])}?removeFromClient={'false' if keep else 'true'}"
                          f"&blocklist={'true' if blocklist else 'false'}", timeout=60)
        config.diag_log("QUEUE_CLEAN", f"Removed '{rec.get('title')}' from Radarr's queue ({why})" + (", blocklisted" if blocklist else ""))
        return True
    except Exception as ex:
        print(f"[WARN] Radarr queue clean: could not remove {rec.get('title')}: {ex}")
        return False


def radarr_grab_movie(download_id):
    """The movie Radarr's 'grabbed' history record names for a download -> movie dict or None."""
    try:
        h = http_pool.arr_req("radarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(download_id))}&pageSize=20", timeout=30) or {}
        ids = {int(r["movieId"]) for r in (h.get("records") if isinstance(h, dict) else h) or [] if r.get("eventType") == "grabbed" and r.get("movieId")}
        if len(ids) != 1:
            return None
        return http_pool.arr_req("radarr", "GET", f"/api/v3/movie/{ids.pop()}", timeout=30) or None
    except Exception:
        return None


def _hunter_sent_for(m, rec):
    """The Hunter sent this very download for this film: its release name was checked then ('Ranma 1/2 Big Trouble in
    Nekonron, China (1991)'), only the torrent inside is called 'Ranma 1/2 Movie 1 (1991)'. Radarr's grab record has to
    carry the name the Hunter sent, and the download's own name no other year. -> bool"""
    try:
        with db.db_conn() as c:
            r = c.execute("SELECT pushed_title FROM hunt_log WHERE item_key=? AND pushed_at > ?", (f"radarr:movie:{int(m['id'])}", int(time.time()) - 30 * _DAY)).fetchone()
        if not r or not r["pushed_title"]:
            return False
        sent = parser.norm_title(arrs.sent_names(r["pushed_title"])[0])
        h = http_pool.arr_req("radarr", "GET", f"/api/v3/history/movie?movieId={int(m['id'])}", timeout=30) or []
        if not any(e.get("eventType") == "grabbed" and e.get("downloadId") == rec.get("downloadId") and parser.norm_title(e.get("sourceTitle") or "") == sent for e in h):
            return False
        y = parser.extract_source_year(rec.get("title") or "")
        return not (y and m.get("year") and all(abs(int(y) - z) > 1 for z in audit.movie_years(m)))
    except Exception:
        return False


def fix_blocked_radarr():
    """Radarr grabs a film by its own search and then refuses it: 'matched to movie by ID, manual import required',
    'unable to parse file'. The movie it was grabbed for is known, so its main video file is imported to it when the
    file names that movie (and its instalment number, if the title has one). A pack of numbered films ('Akito the
    Exiled 01-05') goes in file by file, each to the Radarr movie with that number, only when every main file has
    exactly one such movie still without a file. -> downloads imported"""
    if not config.ANIME_RADARR_URL:
        return 0
    q = http_pool.arr_req("radarr", "GET", "/api/v3/queue?pageSize=500&includeMovie=true&includeUnknownMovieItems=true", timeout=60) or {}
    movies = None
    done = 0
    for x in q.get("records") or []:
        if x.get("trackedDownloadState") not in ("importBlocked", "importPending") or not x.get("downloadId"):
            continue
        if not x.get("movieId"):
            # Radarr lost track of which movie it was ('matched to movie by ID'): its grab record still says
            g = radarr_grab_movie(x["downloadId"])
            if not g:
                continue
            x = dict(x, movieId=g["id"], movie=g)
        msgs = " ".join(m for st in x.get("statusMessages") or [] for m in st.get("messages") or [])
        m = x.get("movie") or {}
        # 'suspected multi-part file': the part is the film's own ('Sailor Moon Cosmos the Movie Part 1')
        own_part = "suspected multi-part" in msgs and _re.search(r"(?i)\b(?:part|chapter)\b", m.get("title") or "")
        if not (_RE_RADARR_FIXABLE.search(msgs) or own_part) or _RE_NO_IMPORT.search(msgs):
            continue
        try:
            items = http_pool.arr_req("radarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(x['downloadId'])}"
                                      "&filterExistingFiles=false", timeout=120) or []
        except Exception as ex:
            print(f"[WARN] Radarr import fix: manual import list failed for {x.get('title')}: {ex}")
            continue
        vids = sorted((i for i in items if str(i.get("path") or "").lower().endswith(_VIDEO)), key=lambda i: -int(i.get("size") or 0))
        if not vids:
            if x.get("status") == "completed" and not int(x.get("sizeleft") or 0) and _radarr_folder_empty(x):
                # a finished download whose files are gone (cleaned up or moved away): nothing can ever be imported.
                # Cleared without blocklisting, so the release can still be grabbed again.
                if _radarr_remove_queue(x, blocklist=False, why="its downloaded files no longer exist"):
                    done += 1
            continue
        mains = [v for v in vids if int(v.get("size") or 0) > 0.3 * int(vids[0].get("size") or 1)]
        def quality(v):
            for c in (v.get("quality"), x.get("quality")):
                if ((c or {}).get("quality") or {}).get("id"):
                    return c
            # no quality anywhere in the names ('[To-Y_RC]_BB_Fish_[221e2bc5].mp4'): by its size, else DVD, as when it was sent
            return _quality_by_size(os.path.basename(str(v.get("path") or ""))) or {"quality": {"id": 2, "name": "DVD"}, "revision": {"version": 1, "real": 0, "isRepack": False}}
        plan = []
        if len(mains) == 1:
            v = mains[0]
            if m.get("hasFile"):
                print(f"[IMPORT] Left for review (Radarr): '{m.get('title')}' already has a file; '{x.get('title')}' is only worth importing if it is an upgrade (Arr Guard lists it)")
                continue
            if not (_radarr_file_fits(os.path.basename(v["path"]), m) or _radarr_file_fits(x.get("title") or "", m) or _hunter_sent_for(m, x)):
                print(f"[IMPORT] Left for review (Radarr): '{x.get('title')}' doesn't clearly name '{m.get('title')}'")
                continue
            plan.append((v, m))
        else:
            if movies is None:
                movies = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []
            coll = (m.get("collection") or {}).get("tmdbId")
            pool = [c for c in movies if not c.get("hasFile") and (c["id"] == m.get("id") or (coll and (c.get("collection") or {}).get("tmdbId") == coll))]
            for v in mains:
                fits = [c for c in pool if _radarr_file_fits(os.path.basename(v["path"]), c)]
                if len(fits) == 1:
                    plan.append((v, fits[0]))
            if not plan or len({c["id"] for _, c in plan}) != len(plan) or m.get("id") not in {c["id"] for _, c in plan}:
                print(f"[IMPORT] Left for review (Radarr): pack '{x.get('title')}' doesn't map file by file to your movies")
                continue
        files = [{"path": v["path"], "movieId": int(c["id"]), "quality": quality(v), "languages": v.get("languages") or x.get("languages") or [],
                  "releaseGroup": v.get("releaseGroup") or "", "downloadId": x["downloadId"], "indexerFlags": 0} for v, c in plan]
        if any(not ((f["quality"] or {}).get("quality") or {}).get("id") for f in files):
            continue
        arrs.manual_import("radarr", files)
        config.diag_log("IMPORT", f"Radarr: imported '{x.get('title')}' to " + ", ".join(f"'{c.get('title')}'" for _, c in plan))
        done += 1
    return done
