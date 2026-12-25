"""Direct anime data sources, used before (and instead of) web search.

- manami-project's anime-offline-database: one weekly JSON-lines file of ~40,000 anime that links each entry's
  AniDB, MyAnimeList, AniList and Kitsu ids, with synonyms, type (TV/MOVIE/OVA/SPECIAL...), episode count, year,
  episode length and related entries. Stored in SQLite and looked up locally: no rate limits, no CAPTCHAs.
- Kitsu's public API: episode lists (number, title, air date, length) as a second opinion beside AniDB/TVDB.
  It replaces Jikan (the unofficial MyAnimeList API), which stopped answering in late 2026.
- TMDB episode groups (optional, TMDB_API_KEY): the alternative episode orders (DVD, absolute, story arc...) TMDB
  lists for a show, for the Arr Guard planner's episode-order check.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

from . import config, db, parser

MANAMI_URL = "https://github.com/manami-project/anime-offline-database/releases/latest/download/anime-offline-database.jsonl"
MANAMI_MAX_AGE_DAYS = 7
_UA = {"User-Agent": "shoko-ai-matcher (https://github.com/Dumbkid234/shoko-ai-matcher; self-hosted anime library tool)"}
_refresh_lock = threading.Lock()
_RE_SRC = {
    "anidb": re.compile(r"anidb\.net/anime/(\d+)"),
    "mal": re.compile(r"myanimelist\.net/anime/(\d+)"),
    "anilist": re.compile(r"anilist\.co/anime/(\d+)"),
    "kitsu": re.compile(r"kitsu\.(?:app|io)/anime/(\d+)"),
}


def _ensure_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS manami (
        id INTEGER PRIMARY KEY, anidb_id INTEGER, mal_id INTEGER, anilist_id INTEGER, kitsu_id INTEGER,
        title TEXT, type TEXT, episodes INTEGER, year INTEGER, season TEXT, duration_s INTEGER, status TEXT,
        synonyms_json TEXT, related_json TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS manami_titles (norm TEXT NOT NULL, mid INTEGER NOT NULL)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_manami_titles ON manami_titles(norm)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_manami_anidb ON manami(anidb_id)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_manami_mal ON manami(mal_id)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_manami_anilist ON manami(anilist_id)")


def _ids(urls):
    out = {}
    for u in urls or []:
        for k, rx in _RE_SRC.items():
            m = rx.search(u)
            if m and k not in out:
                out[k] = int(m.group(1))
    return out


def manami_age_days():
    v = db.get_setting("manami_updated", "")
    return (time.time() - float(v)) / 86400 if v else None


def refresh_manami(force=False):
    """Download the database (streamed line by line, ~60 MB) and rebuild the local tables. -> entries stored, or 0
    when it was fresh enough / another refresh is running / the download failed (the old copy is kept)."""
    age = manami_age_days()
    if not force and age is not None and age < MANAMI_MAX_AGE_DAYS:
        return 0
    if not _refresh_lock.acquire(blocking=False):
        return 0
    try:
        rows, titles = [], []
        with urllib.request.urlopen(urllib.request.Request(MANAMI_URL, headers=_UA), timeout=120) as resp:
            for n, line in enumerate(resp):
                if not line.strip():
                    continue
                e = json.loads(line)
                if "sources" not in e:
                    continue   # the header line
                ids = _ids(e.get("sources"))
                rel = _ids_list(e.get("relatedAnime"))
                dur = (e.get("duration") or {}).get("value")
                season = e.get("animeSeason") or {}
                mid = len(rows) + 1
                rows.append((mid, ids.get("anidb"), ids.get("mal"), ids.get("anilist"), ids.get("kitsu"), e.get("title") or "",
                             e.get("type") or "", e.get("episodes"), season.get("year"), season.get("season"),
                             int(dur) if dur else None, e.get("status") or "",
                             json.dumps((e.get("synonyms") or [])[:25], ensure_ascii=False), json.dumps(rel)))
                seen = set()
                for t in [e.get("title")] + list(e.get("synonyms") or []):
                    nt = parser.norm_title(t)
                    if nt and nt not in seen and len(nt) >= 2:
                        seen.add(nt)
                        titles.append((nt, mid))
        if len(rows) < 10000:
            raise RuntimeError(f"only {len(rows)} entries downloaded")
        with db.db_conn() as c:
            _ensure_tables(c)
            c.execute("DELETE FROM manami")
            c.execute("DELETE FROM manami_titles")
            c.executemany("INSERT INTO manami VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            c.executemany("INSERT INTO manami_titles VALUES (?,?)", titles)
        db.set_setting("manami_updated", str(time.time()))
        print(f"[ANIMEDB] anime-offline-database refreshed: {len(rows)} entries, {len(titles)} titles")
        return len(rows)
    except Exception as ex:
        print(f"[WARN] anime-offline-database refresh failed (keeping the old copy): {ex}")
        return 0
    finally:
        _refresh_lock.release()


def _ids_list(urls):
    """relatedAnime urls -> [{'anidb': 1}, {'mal': 5}, ...] keeping one id per entry (AniDB preferred)."""
    out = []
    for u in urls or []:
        d = _ids([u])
        if d:
            out.append(d)
    return out[:40]


def _row(r):
    d = {"title": r["title"], "type": r["type"], "episodes": r["episodes"], "year": r["year"], "season": r["season"],
         "episode_minutes": round(r["duration_s"] / 60) if r["duration_s"] else None, "status": r["status"],
         "anidb_id": r["anidb_id"], "mal_id": r["mal_id"], "anilist_id": r["anilist_id"], "kitsu_id": r["kitsu_id"]}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _ready():
    try:
        with db.db_conn() as c:
            _ensure_tables(c)
            if c.execute("SELECT 1 FROM manami LIMIT 1").fetchone():
                return True
    except Exception:
        return False
    # First use: build it in the background, answer 'nothing' meanwhile
    threading.Thread(target=refresh_manami, kwargs={"force": True}, daemon=True).start()
    return False


def lookup_title(title, limit=8):
    """Entries whose main title or a synonym equals the title (normalised). Exact matches only: a fuzzy hit here
    would be trusted as an id. -> [entry dict]"""
    nt = parser.norm_title(title)
    if not nt or not _ready():
        return []
    with db.db_conn() as c:
        rows = c.execute("SELECT DISTINCT m.* FROM manami_titles t JOIN manami m ON m.id=t.mid WHERE t.norm=? LIMIT ?", (nt, limit)).fetchall()
    return [_row(r) for r in rows]


def longer_titles(title, limit=80):
    """Entries whose title starts with this one and goes on: 'Getter Robo' -> Getter Robo G, Getter Robo Arc... -> [entry dict]"""
    nt = parser.norm_title(title)
    if len(nt) < 4 or not _ready():
        return []
    with db.db_conn() as c:
        rows = c.execute("SELECT DISTINCT m.* FROM manami_titles t JOIN manami m ON m.id=t.mid WHERE t.norm>? AND t.norm<? LIMIT ?", (nt + " ", nt + "!", limit)).fetchall()
    return [_row(r) for r in rows]


def by_id(anidb_id=None, mal_id=None, anilist_id=None):
    if not _ready():
        return None
    col, val = ("anidb_id", anidb_id) if anidb_id else ("mal_id", mal_id) if mal_id else ("anilist_id", anilist_id)
    if not val:
        return None
    with db.db_conn() as c:
        r = c.execute(f"SELECT * FROM manami WHERE {col}=? LIMIT 1", (int(val),)).fetchone()
    if not r:
        return None
    d = _row(r)
    d["synonyms"] = json.loads(r["synonyms_json"] or "[]")[:10]
    d["related"] = json.loads(r["related_json"] or "[]")
    return d


def related_titles(anidb_id=None, mal_id=None):
    """Titles of the entries manami lists as related (no relation type: sequel/prequel/side story are not told
    apart). Used when Jikan's typed MyAnimeList relations are unavailable. -> ['Title (TYPE, year)', ...]"""
    e = by_id(anidb_id=anidb_id, mal_id=mal_id)
    if not e:
        return []
    out = []
    with db.db_conn() as c:
        for rel in e.get("related") or []:
            col, val = next(((f"{k}_id", v) for k, v in rel.items() if k in ("anidb", "mal", "anilist")), (None, None))
            if not col:
                continue
            r = c.execute(f"SELECT title, type, year FROM manami WHERE {col}=? LIMIT 1", (int(val),)).fetchone()
            if r:
                t = f"{r['title']} ({r['type'] or '?'}, {r['year'] or '?'})"
                if t not in out:
                    out.append(t)
    return out[:15]


def describe(title):
    """Agent tool: what the offline database knows about a title (or 'not found')."""
    hits = lookup_title(title)
    if not hits:
        return {"found": False, "note": "No exact title/synonym match in anime-offline-database (it is updated weekly and may lag new shows); try another spelling, AniList or web search."}
    return {"found": True, "entries": hits}


# ---------------------------------------------------------------------------------------------------- Kitsu

def _get_json(url, timeout=15, headers=None):
    req = urllib.request.Request(url, headers=dict(_UA, Accept="application/vnd.api+json, application/json", **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def kitsu_episodes(anidb_id=None, kitsu_id=None, title=None, ep_min=None, ep_max=None):
    """Kitsu's episode list for a show (by AniDB id via the offline database, Kitsu id, or exact title).
    -> {"kitsu_id", "show", "episodes": [{number, title, air_date, minutes}]} or {"error"}"""
    if not kitsu_id:
        e = by_id(anidb_id=anidb_id) if anidb_id else None
        if not e and title:
            hits = [h for h in lookup_title(title) if h.get("kitsu_id")]
            e = hits[0] if hits else None
        kitsu_id = (e or {}).get("kitsu_id")
        if not kitsu_id:
            return {"error": "No Kitsu id known for this show"}
    key = f"kitsu_eps:{int(kitsu_id)}"
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
        r = c.execute("SELECT results_json, at FROM web_cache WHERE q=?", (key,)).fetchone()
    if r and time.time() - r["at"] < 7 * 86400:
        eps = json.loads(r["results_json"])
    else:
        eps, url = [], f"https://kitsu.app/api/edge/anime/{int(kitsu_id)}/episodes?page%5Blimit%5D=20&sort=number"
        try:
            for _ in range(60):   # up to 1200 episodes
                d = _get_json(url)
                for x in d.get("data") or []:
                    a = x.get("attributes") or {}
                    t = a.get("canonicalTitle") or (a.get("titles") or {}).get("en_us") or (a.get("titles") or {}).get("en_jp") or ""
                    eps.append({"number": a.get("number"), "season": a.get("seasonNumber"), "title": t[:120],
                                "air_date": a.get("airdate"), "minutes": a.get("length")})
                url = (d.get("links") or {}).get("next")
                if not url:
                    break
        except Exception as ex:
            return {"error": f"Kitsu request failed: {ex}"}
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO web_cache (q, results_json, at) VALUES (?, ?, ?)", (key, json.dumps(eps), int(time.time())))
    sel = [x for x in eps if (ep_min is None or (x.get("number") or 0) >= ep_min) and (ep_max is None or (x.get("number") or 0) <= ep_max)]
    return {"kitsu_id": int(kitsu_id), "total_episodes": len(eps), "episodes": sel[:40]}


# ---------------------------------------------------------------------------------------------------- TMDB

_TMDB_GROUP_TYPES = {1: "Original air date", 2: "Absolute", 3: "DVD", 4: "Digital", 5: "Story arc", 6: "Production", 7: "TV"}


def tmdb_live_action(title, year):
    """TMDB knows a film of this title from that year (one year either way) and it isn't animated (no Animation
    genre): a live-action film, such as Lupin III's 1974 'Strange Psychokinetic Strategy' that TVDB lists among the
    anime's specials. Unknown (no key, no match, an error) -> False. -> bool"""
    key = getattr(config, "TMDB_API_KEY", "")
    title = re.sub(r"\s+", " ", str(title or "")).strip()
    if not key or not title or not year:
        return False
    ck = f"tmdb_la2:{title.lower()}:{int(year)}"
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
        r = c.execute("SELECT results_json, at FROM web_cache WHERE q=?", (ck,)).fetchone()
    if r and time.time() - r["at"] < 30 * 86400:
        return bool(json.loads(r["results_json"]))
    bearer = len(key) > 40
    q = urllib.parse.urlencode({"query": title} if bearer else {"query": title, "api_key": key})
    out = False
    try:
        d = _get_json(f"https://api.themoviedb.org/3/search/movie?{q}", headers={"Authorization": f"Bearer {key}"} if bearer else None)
        nt = parser.norm_title(title)
        for m in (d or {}).get("results") or []:
            y = str(m.get("release_date") or "")[:4]
            names = {parser.norm_title(m.get("title") or ""), parser.norm_title(m.get("original_title") or "")}
            if y.isdigit() and abs(int(y) - int(year)) <= 1 and any(n and (n == nt or n in nt or nt in n) for n in names):
                g = m.get("genre_ids") or []
                out = bool(g) and 16 not in g and 99 not in g   # not animated, not a documentary ('The Era of Space Battleship Yamato')
                break
    except Exception:
        return False
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO web_cache (q, results_json, at) VALUES (?,?,?)", (ck, json.dumps(out), int(time.time())))
    return out


def tmdb_episode_orders(tmdb_id):
    """The alternative episode orders TMDB lists for a show (needs TMDB_API_KEY, free from themoviedb.org).
    -> [{"name", "type", "episodes", "groups"}] ([] without a key or on failure)"""
    key = getattr(config, "TMDB_API_KEY", "")
    if not key or not tmdb_id:
        return []
    ck = f"tmdb_eg:{int(tmdb_id)}"
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
        r = c.execute("SELECT results_json, at FROM web_cache WHERE q=?", (ck,)).fetchone()
    if r and time.time() - r["at"] < 14 * 86400:
        return json.loads(r["results_json"])
    # v4 read tokens are long JWTs (Bearer header); v3 keys are 32 hex characters (query parameter)
    bearer = len(key) > 40
    url = f"https://api.themoviedb.org/3/tv/{int(tmdb_id)}/episode_groups" + ("" if bearer else f"?api_key={urllib.parse.quote(key)}")
    try:
        d = _get_json(url, headers={"Authorization": f"Bearer {key}"} if bearer else None)
    except Exception as ex:
        print(f"[WARN] TMDB episode groups failed for {tmdb_id}: {str(ex).replace(key, '***')[:160]}")
        return []
    out = [{"name": g.get("name"), "type": _TMDB_GROUP_TYPES.get(g.get("type"), str(g.get("type"))),
            "episodes": g.get("episode_count"), "groups": g.get("group_count")} for g in d.get("results") or []]
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO web_cache (q, results_json, at) VALUES (?, ?, ?)", (ck, json.dumps(out), int(time.time())))
    return out
