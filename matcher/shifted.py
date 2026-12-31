"""Files that sit one slot off in Sonarr, across the whole library.

TVDB inserts or reorders episodes, and Sonarr then shows every later file under the wrong title: Pokémon S08E10-E52 all held the
episode before the one they were named for, and 'Vanity Affair' (S08E09) was searched for although it lay in slot 10. The audit
of new files never sees that, and AniBridge's list still had TVDB's old numbers.

Proof asked for: AniDB's hash knows the file, and Sonarr has that very episode, by title and day, in another slot. Then the file
is moved there by the remap (renamed only, journalled, can be undone), whole chains at once. Nothing is deleted, nothing overwritten."""
import collections
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from . import arrs, audit, config, db, http_pool, parser

EVERY_DAYS = 7
_GENERIC = re.compile(r"(?:episode|part|volume|vol|ova|oad|movie|special|tba|tbd)? ?s?\d*")
_KINDS = ("Episode", "Special", "Other")


def _norm(t):
    # without accents: TVDB's 'The Kümmel Incident' is AniDB's 'The Kummel Incident'
    return parser.norm_title("".join(c for c in unicodedata.normalize("NFKD", t or "") if not ("\u0300" <= c <= "\u036f")))


def right_slot(me, eps, twins=(), taken=(), special=False):
    """Sonarr's episode that is this AniDB episode: its title (in any language AniDB has) within a week of its day, a similar title on
    the day itself, or the only one of that day. me: {type, number, titles, air}; twins: AniDB days with two episodes. -> episode or None"""
    day = parser.parse_date(me["air"])
    eps = [e for e in eps if e["id"] not in taken]
    if me["type"] in _KINDS:
        # AniDB lacks the day, or TVDB has only the month (Legend of the Galactic Heroes, 'To Terra' to 'A Cascade of Blood'): a whole title
        # that one episode of either has says it alone
        same = [e for e in eps if (int(e.get("seasonNumber") or 0) > 0 or special) and _norm(e.get("title")) in me["titles"] and not _GENERIC.fullmatch(_norm(e.get("title"))) and len(_norm(e.get("title"))) >= 8]
        if len(same) == 1 and sum(1 for x in me.get("all") or [me] if _norm(same[0].get("title")) in x["titles"]) == 1 \
                and (not day or not parser.parse_date(same[0].get("airDate")) or abs((parser.parse_date(same[0]["airDate"]) - day).days) <= 45):
            return same[0]
    if not day:
        return None
    pool = [(e, parser.parse_date(e.get("airDate"))) for e in eps if (int(e.get("seasonNumber") or 0) > 0) == (me["type"] == "Episode")]
    if me["type"] != "Episode":
        pool = [(e, parser.parse_date(e.get("airDate"))) for e in eps]
    exact = [e for e, d in pool if d and abs((d - day).days) <= 7 and _norm(e.get("title")) in me["titles"] and not _GENERIC.fullmatch(_norm(e.get("title")))]
    if exact:
        return exact[0] if len(exact) == 1 else None
    # a long title that only one episode has needs no day: 'The Man from the South / A Hostage with No Compromises' was broadcast late
    far = [e for e, _ in pool if _norm(e.get("title")) in me["titles"] and len(_norm(e.get("title")).split()) >= 4 and len(_norm(e.get("title"))) >= 16]
    if far:
        return far[0] if len(far) == 1 else None
    of_day = [e for e, d in pool if d == day]
    like = [e for e in of_day if any(parser.titles_genuinely_match(e.get("title"), t) for t in me["titles"])]
    if len(like) == 1:
        return like[0]
    if not of_day:      # a similar title within the week, and no second one: 'Hostility Passing-By / A Fruitless Lunchtime'
        near = [e for e, d in pool if d and abs((d - day).days) <= 7 and any(parser.titles_agree(_norm(e.get("title")), t) for t in me["titles"])
                and any(parser.titles_genuinely_match(e.get("title"), t) for t in me["titles"])]
        if len(near) == 1:
            return near[0]
    return of_day[0] if not taken and len(of_day) == 1 and me["air"][:10] not in twins and not like else None


def plan_series(eps, files, known):
    """eps: Sonarr's episodes; files: {file id: file}; known: {file id: [AniDB episode the hash proves, with 'all' = the entry's episodes]}:
    more than one when two entries list the same episode (Haruhi's 2006 and 2009 seasons).
    Seasons where at least one file is provably under another episode's name are looked at whole. -> [(file, from, to, me)]"""
    held = collections.defaultdict(list)
    for e in eps:
        if e.get("episodeFileId") in files:
            held[e["episodeFileId"]].append(e)
    one = {f: es[0] for f, es in held.items() if len(es) == 1 and f in known}
    seasons = set()
    for f, e in one.items():
        t, d = _norm(e.get("title")), parser.parse_date(e.get("airDate"))
        if not d or not t or _GENERIC.fullmatch(t) or any(t in me["titles"] or me["type"] not in _KINDS for me in known[f]):
            continue
        for me in known[f]:
            mine = parser.parse_date(me["air"])
            other = [x for x in me["all"] if x["id"] != me["id"] and x["type"] in _KINDS and t in x["titles"]]
            if len(other) == 1 and len(t) >= 8 and (int(e.get("seasonNumber") or 0) or other[0]["type"] == me["type"]):
                to = right_slot(me, eps, special=not int(e.get("seasonNumber") or 0))
                if to and to["id"] != e["id"] and _norm(to.get("title")) in me["titles"]:
                    seasons.add(int(e.get("seasonNumber") or 0))      # its name belongs to another file, and its own to another slot
                    continue
            if len(other) == 1 and mine and abs((mine - d).days) > 3:
                od = parser.parse_date(other[0]["air"])
                if od and abs((od - d).days) <= 3:
                    seasons.add(int(e.get("seasonNumber") or 0))
    # where the chain leads: the seasons its files belong in are looked at too
    for _ in range(3):
        more = {int(to.get("seasonNumber") or 0) for f, e in one.items() if int(e.get("seasonNumber") or 0) in seasons
                for me in known[f][:1] for to in [right_slot(me, eps)] if to} - seasons - {0}
        if not more:
            break
        seasons |= more
    out, sure, open_ = [], {}, []
    for f, e in one.items():
        if int(e.get("seasonNumber") or 0) not in seasons:
            continue
        found = {}
        for me in known[f]:
            if me["type"] in _KINDS:
                days = collections.Counter(str(x["air"])[:10] for x in me["all"] if x["type"] == "Episode")
                sp = not int(e.get("seasonNumber") or 0)
                to = right_slot(me, eps, {d for d, n in days.items() if n > 1}, special=sp)
                if to and not (sp and _norm(to.get("title")) not in me["titles"]):      # a special moves only to its own title
                    found[to["id"]] = (to, me)
        if len(found) == 1:
            sure[f] = next(iter(found.values()))
        elif not found:
            open_.append(f)
    # what two slots of one day could be ('The Man from the South / A Fruitless Lunchtime' shares half its title with both) is settled by
    # the other files: one of the two is taken
    taken = {to["id"] for to, _ in sure.values()}
    for f in open_:
        got = {to["id"]: (to, me) for me in known[f] if me["type"] in _KINDS for to in [right_slot(me, eps, (), taken)] if to and int(one[f].get("seasonNumber") or 0)}
        if len(got) == 1:
            sure[f] = next(iter(got.values()))
    # the other half of a swap: a file sits where a proven one belongs, and one of the slots coming free has much the same title as it
    # ('My-Hime Special: The Black Dance / The Last Supper' for AniDB's 'The Black Dance / The Last Supper')
    for _ in range(4):
        aims = {to["id"] for to, _ in sure.values()}
        free = [one[f] for f, (to, _) in sure.items() if to["id"] != one[f]["id"] and one[f]["id"] not in aims]
        more = 0
        for f, e in one.items():
            if f in sure or e["id"] not in aims:
                continue
            fit = {x["id"]: (x, me) for me in known[f] if me["type"] in _KINDS for x in free if any(parser.titles_genuinely_match(x.get("title"), t) for t in me["titles"])}
            if len(fit) == 1:
                sure[f], more = next(iter(fit.values())), 1
                break
        if not more:
            break
    for f, (to, me) in sure.items():
        if to["id"] != one[f]["id"]:
            out.append((files[f], one[f], to, me))
    return out


def _hash_known():
    """Every file AniDB's hash ties to exactly one episode of an entry. -> {path below the library, lower case: [AniDB episode]}"""
    req, out = http_pool.shoko_req, {}
    lock = threading.Lock()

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
            by_entry = [b.get("EpisodeIDs") or [] for b in f.get("SeriesIDs") or []]
            if not by_entry or any(len(x) != 1 or str(x[0].get("Source") or "").lower() != "anidb" for x in by_entry):
                continue
            me = next((eps[int(x[0].get("ID") or 0)] for x in by_entry if int(x[0].get("ID") or 0) in eps), None)
            for loc in f.get("Locations") or [] if me else []:
                with lock:
                    out.setdefault(str(loc.get("RelativePath") or "").strip("/").lower(), []).append(dict(me, all=list(eps.values()), entries=len(by_entry)))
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
        if ok and "still rescanning" not in msg:      # an episode that seemed to be there and isn't is wanted, like any other gap
            now = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=90) or []
            was = {e["id"] for _, e, _, _ in moves if int(e.get("seasonNumber") or 0) > 0}
            gaps = [int(e["id"]) for e in now if e["id"] in was and not e.get("hasFile") and not e.get("monitored")]
            if gaps:
                arrs.monitor(gaps, True)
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
