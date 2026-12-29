"""615 of 1,071 missing specials (Dec 25, 2026) had no AniDB entry in any mapping list: Guyver's OVAs of 1989, Harlock's
'Endless Odyssey', 'Yamato 2520'. Without one a special is only searched by the show's name and never by its own, films don't
go to Radarr, and copies you have already aren't noticed. This finds the entry by what both sides say: related to the show or
named after it, as many episodes as the specials left open in that run, the same first and last day."""
import collections
import datetime
import re
import time

from . import config, db, http_pool, parser

_STOP = set("the a an of no to and in on wa ga movie film ova oad ona special specials part vol volume episode tv edition gekijouban "
            "gekijoban animation ii iii".split())
_UNRELATED = ("Character", "SharedCharacters", "Other")
DAYS = 7              # a show is looked at again after this long
MINUTES = 6           # per run
_cache = {"at": 0.0, "fwd": {}, "rev": {}}


def _table(c):
    c.execute("CREATE TABLE IF NOT EXISTS special_links (tvdb INTEGER, episode INTEGER, anidb_id INTEGER, number INTEGER, how TEXT, at INTEGER, "
              "PRIMARY KEY (tvdb, episode))")
    c.execute("CREATE TABLE IF NOT EXISTS special_links_seen (tvdb INTEGER PRIMARY KEY, at INTEGER)")


def _load():
    if time.time() - _cache["at"] > 600:
        fwd, rev = {}, {}
        try:
            with db.db_conn() as c:
                _table(c)
                for r in c.execute("SELECT * FROM special_links"):
                    fwd[(r["tvdb"], r["episode"])] = (r["anidb_id"], r["number"])
                    rev.setdefault((r["anidb_id"], r["number"]), []).append((r["tvdb"], r["episode"]))
        except Exception as ex:
            print(f"[WARN] Links of specials: {str(ex)[:100]}")
        _cache.update(at=time.time(), fwd=fwd, rev=rev)
    return _cache


def entry_of(tvdb, episode):
    """-> (AniDB entry, number in it) of a special no mapping list knows, or None"""
    return _load()["fwd"].get((int(tvdb or 0), int(episode or 0)))


def special_of(anidb_id, number, tvdb=None):
    """The other way round, as mappings.resolve_anidb_to_tvdb gives it. -> [(tvdb, 0, [episode])]"""
    return [(t, 0, [e]) for t, e in _load()["rev"].get((int(anidb_id or 0), int(number or 0)), []) if not tvdb or t == int(tvdb)]


def _day(s):
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _near(a, b, days):
    return bool(a and b and abs((a - b).days) <= days)


def _words(t, show):
    known = {w for x in show for w in parser.norm_title(x or "").split()}
    return {w for w in parser.norm_title(t or "").split() if w not in known and w not in _STOP and len(w) > 1 and not w.isdigit()}


def link(free, candidates, show):
    """free: the show's specials without an entry (Sonarr's, with a date). candidates: {AniDB id: Shoko's record}.
    show: the show's names. -> {special's number: (AniDB id, number in the entry, how)}, only where one entry fits"""
    free = sorted((e for e in free if _day(e.get("airDate"))), key=lambda e: (e["airDate"], e["episodeNumber"]))
    by, found = {int(e["episodeNumber"]): e for e in free}, collections.defaultdict(dict)
    day = lambda e: _day(e["airDate"])
    for aid, x in candidates.items():
        n, a, z = int(x.get("EpisodeCount") or 0), _day(x.get("AirDate")), _day(x.get("EndDate"))
        if not n or not a or x.get("Type") in ("MusicVideo", "TV"):
            continue
        if x.get("Type") == "Movie" and z == a:
            n = 1   # 'Final Yamato' counts 3 episodes: whole, and in two parts
        got, how = [], ""
        if n == 1:
            own = [_words(t, show) for t in {x.get("Title") or ""} | {t.get("Name") or "" for t in x.get("Titles") or [] if t.get("Language") in ("en", "x-jat")}]
            that_day = [e for e in free if _near(day(e), a, 2)]
            shared = [e for e in that_day if any(_words(e.get("title"), show) & o for o in own)]
            if len(that_day) == 1:
                got, how = that_day, "date"
            elif len(shared) == 1:
                got, how = shared, "date and title"
            elif not that_day:
                same = [e for e in free if abs(day(e).year - a.year) <= 1 and any(w and sum(map(len, w)) >= 5 and w == o for o in own for w in [_words(e.get("title"), show)])]
                got, how = (same, "title") if len(same) == 1 else ([], "")
        elif z:
            run = [e for e in free if a - datetime.timedelta(2) <= day(e) <= z + datetime.timedelta(2)]
            one_day = [e for e in free if _near(day(e), a, 2)]
            if len(run) == n and _near(day(run[0]), a, 2) and _near(day(run[-1]), z, 2):
                got, how = run, "dates"
            elif len(one_day) == n and len({e["airDate"] for e in one_day}) == 1 and one_day[-1]["episodeNumber"] - one_day[0]["episodeNumber"] == n - 1:
                got, how = one_day, "all on the first day"   # TheTVDB gives Harlock's 13 'Endless Odyssey' one date
            else:
                runs = []
                for first in by:
                    g = [by.get(first + i) for i in range(n)]
                    if all(g) and [e["airDate"] for e in g] == sorted(e["airDate"] for e in g) and _near(day(g[0]), a, 45) and _near(day(g[-1]), z, 45):
                        runs.append(g)
                got, how = (runs[0], "run") if len(runs) == 1 else ([], "")
        for i, e in enumerate(got):
            found[int(e["episodeNumber"])][int(aid)] = (int(aid), i + 1, how)
    return {ep: next(iter(v.values())) for ep, v in found.items() if len(v) == 1}


def fits_length(aid, runtime, by_id=None):
    """A list can point a special at the wrong AniDB entry: Kuroko's 2-minute gag short S00E25 at the 90-minute 'Winter Cup
    Highlights', whose first film was then filed there. Lengths that can't both be right undo it. -> bool"""
    if not 0 < int(runtime or 0) <= 10:
        return True
    if by_id is None:
        from . import animedb
        by_id = animedb.by_id
    return int((by_id(anidb_id=int(aid)) or {}).get("episode_minutes") or 0) < 40


def _candidates(ser, taken):
    from . import animedb, mappings
    def record(a):
        try:
            return config.ttl_cached(f"anidb_titles:{int(a)}", 86400, lambda: http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(a)}", timeout=15) or {})
        except Exception:
            return {}
    def related(a):
        try:
            return [int(r["RelatedIDs"]["AniDB"]) for r in config.ttl_cached(
                f"anidb_related:{int(a)}", 86400, lambda: http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(a)}/Relations", timeout=15) or [])
                if r.get("Type") not in _UNRELATED and (r.get("RelatedIDs") or {}).get("AniDB")]
        except Exception:
            return []
    base = {int(a) for a in mappings.MAPPINGS.lookup(tvdb_id=ser["tvdbId"], media_type="show") or []}
    near = {r for a in base for r in related(a)}
    ids = base | near | {r for a in near for r in related(a)}
    # named after the show: by Sonarr's title and by the titles of its AniDB entries ('Uma Musume Pretty Derby: BNW no Chikai')
    called = {ser.get("title") or ""} | {t.get("Name") or "" for a in list(base)[:6] for t in record(a).get("Titles") or []
                                         if t.get("Language") in ("en", "x-jat") and t.get("Type") in ("Main", "Official")}
    for t in {parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", x)) for x in called}:
        if len(t) >= 6:
            ids |= {int(x["anidb_id"]) for x in animedb.longer_titles(t) if x.get("anidb_id")}
    return {a: x for a, x in ((a, record(a)) for a in ids - taken) if x}


def run(now, minutes=MINUTES, dry=False):
    """Every show with a missing special no list knows, once a week. -> {tvdb: links}"""
    from . import hunter, mappings
    mappings.MAPPINGS.refresh_if_needed()
    lists = lambda tvdb, sn, ep: mappings.MAPPINGS.resolve_episode(tvdb_id=tvdb, season=sn, episode=ep, media_type="show") or []
    with db.db_conn() as c:
        _table(c)
        seen = {r["tvdb"] for r in c.execute("SELECT tvdb FROM special_links_seen WHERE at>?", (int(now) - DAYS * 86400,))}
    shows, out, end = {}, {}, time.time() + minutes * 60
    for kind, e in hunter._sonarr_wanted():
        ser = e.get("series") or {}
        if kind == "missing" and e.get("monitored") and not int(e.get("seasonNumber") or 0) and ser.get("tvdbId") and (dry or ser["tvdbId"] not in seen):
            if not lists(ser["tvdbId"], 0, int(e["episodeNumber"])):
                shows[int(e["seriesId"])] = ser
    for sid, ser in shows.items():
        if time.time() > end:
            break
        tvdb = int(ser["tvdbId"])
        try:
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []
            # the entries the lists give to other slots are no candidates: the show's seasons and the specials they do know
            taken = {int(h[0]) for sn in {int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []} - {0} for h in lists(tvdb, sn, 1)}
            free = []
            for e in eps:
                if int(e.get("seasonNumber") or 0) == 0:
                    h = [x for x in lists(tvdb, 0, int(e["episodeNumber"])) if fits_length(x[0], e.get("runtime"))]
                    taken |= {int(x[0]) for x in h if x[1] == "Episode"}
                    free += [] if h else [e]
            show = [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or []]
            out[tvdb] = link(free, _candidates(ser, taken | set(hunter.own_entries(tvdb))), show)
        except Exception as ex:
            print(f"[WARN] Entries of '{ser.get('title')}' specials: {str(ex)[:100]}")
            continue
        if not dry:
            with db.db_conn() as c:
                c.execute("DELETE FROM special_links WHERE tvdb=?", (tvdb,))
                c.executemany("INSERT INTO special_links VALUES (?,?,?,?,?,?)", [(tvdb, ep, a, n, how, int(now)) for ep, (a, n, how) in out[tvdb].items()])
                c.execute("INSERT OR REPLACE INTO special_links_seen VALUES (?,?)", (tvdb, int(now)))
    if not dry:
        _cache["at"] = 0.0
    n = sum(map(len, out.values()))
    if n and not dry:
        config.diag_log("SPECIALS", f"{n} special(s) of {sum(map(bool, out.values()))} show(s) tied to their AniDB entry by count and dates")
    return out
