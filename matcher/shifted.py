"""Files that sit one slot off in Sonarr, across the whole library.

TVDB inserts or reorders episodes, and Sonarr then shows every later file under the wrong title: Pokémon S08E10-E52 all held the
episode before the one they were named for, and 'Vanity Affair' (S08E09) was searched for although it lay in slot 10. The audit
of new files never sees that, and AniBridge's list still had TVDB's old numbers.

Proof asked for: AniDB's hash knows the file, and Sonarr has that very episode, by title and day, in another slot. Then the file
is moved there by the remap (renamed only, journalled, can be undone), whole chains at once. Nothing is deleted, nothing overwritten."""
import collections
import re
from concurrent.futures import ThreadPoolExecutor

from . import audit, config, db, http_pool, parser

EVERY_DAYS = 7
_GENERIC = re.compile(r"(?:episode|part|volume|vol|ova|oad|movie|special|tba|tbd)? ?s?\d*")
_KINDS = ("Episode", "Special", "Other")


def _norm(t):
    return parser.norm_title(t or "")


def right_slot(me, eps, twins=()):
    """Sonarr's episode that is this AniDB episode: its title (in any language AniDB has) within a week of its day, a similar title on
    the day itself, or the only one of that day. me: {type, number, titles, air}; twins: AniDB days with two episodes. -> episode or None"""
    day = parser.parse_date(me["air"])
    if not day:
        return None
    pool = [(e, parser.parse_date(e.get("airDate"))) for e in eps if (int(e.get("seasonNumber") or 0) > 0) == (me["type"] == "Episode")]
    if me["type"] != "Episode":
        pool = [(e, parser.parse_date(e.get("airDate"))) for e in eps]
    exact = [e for e, d in pool if d and abs((d - day).days) <= 7 and _norm(e.get("title")) in me["titles"] and not _GENERIC.fullmatch(_norm(e.get("title")))]
    if exact:
        return exact[0] if len(exact) == 1 else None
    of_day = [e for e, d in pool if d == day]
    like = [e for e in of_day if any(parser.titles_genuinely_match(e.get("title"), t) for t in me["titles"])]
    if len(like) == 1:
        return like[0]
    return of_day[0] if len(of_day) == 1 and me["air"][:10] not in twins and not like else None


def plan_series(eps, files, known):
    """eps: Sonarr's episodes; files: {file id: file}; known: {file id: AniDB episode the hash proves, with 'all' = the entry's episodes}.
    Seasons where at least one file is provably under another episode's name are looked at whole. -> [(file, from, to, me)]"""
    held = collections.defaultdict(list)
    for e in eps:
        if e.get("episodeFileId") in files:
            held[e["episodeFileId"]].append(e)
    one = {f: es[0] for f, es in held.items() if len(es) == 1 and f in known}
    seasons = set()
    for f, e in one.items():
        me, t, d = known[f], _norm(e.get("title")), parser.parse_date(e.get("airDate"))
        if not d or not t or _GENERIC.fullmatch(t) or t in me["titles"] or me["type"] not in _KINDS:
            continue
        mine = parser.parse_date(me["air"])
        other = [x for x in me["all"] if x["id"] != me["id"] and x["type"] in _KINDS and t in x["titles"]]
        if len(other) == 1 and mine and abs((mine - d).days) > 3:
            od = parser.parse_date(other[0]["air"])
            if od and abs((od - d).days) <= 3:
                seasons.add(int(e.get("seasonNumber") or 0))
    out = []
    for f, e in one.items():
        if int(e.get("seasonNumber") or 0) not in seasons or known[f]["type"] not in _KINDS:
            continue
        days = collections.Counter(str(x["air"])[:10] for x in known[f]["all"] if x["type"] == "Episode")
        to = right_slot(known[f], eps, {d for d, n in days.items() if n > 1})
        if to and to["id"] != e["id"]:
            out.append((files[f], e, to, known[f]))
    return out


def _hash_known():
    """Every file AniDB's hash ties to exactly one episode. -> {path below the library, lower case: AniDB episode}"""
    req, out = http_pool.shoko_req, {}

    def one(s):
        sid = int((s.get("IDs") or {}).get("ID") or 0)
        fs = (req("GET", f"/api/v3/Series/{sid}/File?include=XRefs&pageSize=0", timeout=120) or {}).get("List") or []
        if not fs:
            return
        eps = {}
        for e in (req("GET", f"/api/v3/Series/{sid}/Episode?pageSize=0&includeDataFrom=AniDB&includeMissing=true", timeout=120) or {}).get("List") or []:
            a = e.get("AniDB") or {}
            i = int((e.get("IDs") or {}).get("ID") or 0)
            eps[i] = {"id": i, "type": a.get("Type"), "number": a.get("EpisodeNumber"), "title": e.get("Name") or "", "air": str(a.get("AirDate") or ""),
                      "titles": {_norm(t.get("Name")) for t in a.get("Titles") or []} | {_norm(e.get("Name"))} - {""}}
        for f in fs:
            xs = [e for b in f.get("SeriesIDs") or [] for e in b.get("EpisodeIDs") or []]
            if len(xs) == 1 and str(xs[0].get("Source") or "").lower() == "anidb" and int(xs[0].get("ID") or 0) in eps:
                for loc in f.get("Locations") or []:
                    out[str(loc.get("RelativePath") or "").strip("/").lower()] = dict(eps[int(xs[0]["ID"])], all=list(eps.values()))
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, (req("GET", "/api/v3/Series?pageSize=0", timeout=120) or {}).get("List") or []))
    return out


def find():
    """-> [(series, [(file, from, to, AniDB episode)])]"""
    known, out = _hash_known(), []

    def one(s):
        folder = str(s.get("path") or "").rstrip("/").rsplit("/", 1)[-1]
        files = {int(f["id"]): f for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(s['id'])}", timeout=90) or []}
        mine = {i: known[k] for i, f in files.items() for k in [f"{folder}/{f.get('relativePath')}".lower()] if k in known}
        if mine:
            moves = plan_series(http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=90) or [], files, mine)
            if moves:
                out.append((s, moves))
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, [s for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=90) or [] if (s.get("statistics") or {}).get("episodeFileCount")]))
    return out


def _slot(e):
    return f"S{int(e['seasonNumber']):02d}E{int(e['episodeNumber']):02d}"


def note(s, moves):
    """The findings as the audit's own rows, which the remap works from"""
    for f, e, to, me in moves:
        audit.upsert_arr_audit(f"shift:sonarr:{int(f['id'])}", "post_hash", "sonarr", "blatant", s["title"], f"{_slot(e)} - {e.get('title')}",
                               f"AniDB's hash: {me['type']} {me['number']} '{me['title']}' ({me['air'][:10]})",
                               f"Actually belongs in Sonarr {_slot(to)} ('{to.get('title')}'): the slot's title and day are another episode's", arr_file_id=int(f["id"]))


def run():
    """Weekly. -> (ok, message)"""
    if not config.ANIME_SONARR_URL:
        return True, "No Sonarr"
    moved, left, lines = 0, 0, []
    for s, moves in find():
        if audit.protected_show(s.get("tvdbId")):
            continue
        note(s, moves)
        auto = db.get_setting("guard_auto", "false").lower() == "true"
        ok, msg = audit.execute_sonarr_remap(s["title"]) if auto else (False, "Arr Guard is off")
        with db.db_conn() as c:
            n = c.execute("SELECT COUNT(*) FROM arr_audits WHERE audit_key LIKE 'shift:%' AND title=? AND status='remapped' AND updated_at > datetime('now','-1 hour')", (s["title"],)).fetchone()[0]
            if auto:    # what couldn't move (its place is taken by a right file) is a second copy: no job for the guard, which might delete one
                c.execute("DELETE FROM arr_audits WHERE audit_key LIKE 'shift:%' AND title=? AND status='open'", (s["title"],))
        moved += n
        left += len(moves) - n
        lines.append(f"{s['title']}: {n} of {len(moves)} moved" + ("" if ok else f" ({msg[:80]})"))
    msg = f"Files in the wrong slot: {moved} moved, {left} left" + (": " + " | ".join(lines[:8]) if lines else "")
    if lines:
        config.diag_log("REMAP", msg)
    return True, msg
