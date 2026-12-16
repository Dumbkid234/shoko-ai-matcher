"""Link Shoko series that have no TMDB link (Shokofin/Jellyfin use it for posters and metadata).

Shoko matches TMDB by its own search and misses small entries (OVAs, Pokémon specials, old films). The community
mapping lists (Anime-Lists / Kometa / AniBridge, already loaded for matching) often know the TMDB id: a movie for a
one-episode entry, a show otherwise. After linking, the TMDB title must share a word with one of the AniDB titles,
or the link is removed again. Entries with no TMDB id anywhere (a one-minute promo clip) are left as they are.
"""
import re
import time

from . import audit, config, db, http_pool, mappings

RECHECK_DAYS = 14


def _ensure_table():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS tmdb_link_log (series_id INTEGER PRIMARY KEY, name TEXT, checked_at INTEGER, result TEXT)")


def _reverse(index):
    out = {}
    for k, v in index.items():
        for a in (v if isinstance(v, (set, list, tuple)) else [v]):
            out.setdefault(int(a), set()).add(int(k))
    return out


def _titles(sid):
    try:
        a = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/AniDB", timeout=30) or {}
        return [a.get("Title") or ""] + [t.get("Name") or "" for t in a.get("Titles") or []]
    except Exception:
        return []


def _agrees(tmdb_title, names):
    tw = audit._title_tokens(re.sub(r"[^\w\s]", " ", tmdb_title or ""))
    return bool(tw) and any(tw & audit._title_tokens(re.sub(r"[^\w\s]", " ", n)) for n in names if n)


def run(dry=False):
    """-> (ok, message)"""
    _ensure_table()
    from .anidata import shoko_list_all
    mappings.MAPPINGS.refresh_if_needed()
    movies, shows = _reverse(mappings.MAPPINGS.by_tmdb_movie), _reverse(mappings.MAPPINGS.by_tmdb_show)
    now = int(time.time())
    with db.db_conn() as c:
        recent = {r["series_id"] for r in c.execute("SELECT series_id FROM tmdb_link_log WHERE checked_at > ?", (now - RECHECK_DAYS * 86400,))}
    linked, unknown, wrong = [], 0, []
    for s in shoko_list_all("/api/v3/Series"):
        ids = s.get("IDs") or {}
        t = ids.get("TMDB") or {}
        sid, aid = int(ids.get("ID") or 0), int(ids.get("AniDB") or 0)
        if not sid or not aid or t.get("Movie") or t.get("Show") or sid in recent:
            continue
        mv, sh = movies.get(aid) or set(), shows.get(aid) or set()
        result = "no TMDB id in the mapping lists"
        try:
            if len(mv) == 1 or (len(sh) == 1 and not mv):
                kind = "Movie" if len(mv) == 1 else "Show"
                tid = next(iter(mv if kind == "Movie" else sh))
                body = {"ID": tid, "Refresh": True}
                if kind == "Movie":
                    eps = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/Episode?pageSize=50&includeDataFrom=AniDB", timeout=30) or {}
                    eps = eps.get("List", eps) if isinstance(eps, dict) else eps
                    main = [e for e in eps or [] if ((e.get("AniDB") or {}).get("Type") or "Normal") in ("Normal", "Episode")]
                    if not main:
                        raise ValueError("no main episode to attach the movie to")
                    body["EpisodeID"] = int(main[0]["IDs"]["AniDB"])
                if dry:
                    result = f"would link TMDB {kind} {tid}"
                    linked.append(f"{s.get('Name')} -> TMDB {kind} {tid}")
                else:
                    http_pool.shoko_req("POST", f"/api/v3/Series/{sid}/TMDB/{kind}", payload=body, timeout=60)
                    got = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/TMDB/{kind}", timeout=60) or []
                    got = got if isinstance(got, list) else [got]
                    tt = next((g.get("Title") or g.get("OriginalTitle") or "" for g in got if int(g.get("ID") or 0) == tid), "")
                    if tt and not _agrees(tt, [s.get("Name") or ""] + _titles(sid)):
                        http_pool.shoko_req("DELETE", f"/api/v3/Series/{sid}/TMDB/{kind}", payload={"ID": tid}, timeout=60)
                        wrong.append(f"{s.get('Name')} (TMDB '{tt}')")
                        result = f"mapping's TMDB {kind} {tid} '{tt}' didn't match: unlinked"
                    else:
                        linked.append(f"{s.get('Name')} -> TMDB {kind} {tid}" + (f" '{tt}'" if tt else ""))
                        result = f"linked TMDB {kind} {tid}"
            else:
                unknown += 1
                if len(mv) > 1 or len(sh) > 1:
                    result = f"several TMDB ids in the mapping lists ({sorted(mv | sh)[:4]}): left for you"
        except Exception as ex:
            result = f"error: {str(ex)[:150]}"
        if not dry:
            with db.db_conn() as c:
                c.execute("INSERT OR REPLACE INTO tmdb_link_log (series_id, name, checked_at, result) VALUES (?, ?, ?, ?)", (sid, s.get("Name"), now, result))
    msg = (f"TMDB links: {'would link' if dry else 'linked'} {len(linked)} series" + (f", {unknown} have no known TMDB id" if unknown else "")
           + (f", {len(wrong)} mapping id(s) rejected" if wrong else ""))
    config.diag_log("TMDB", msg + (" | " + "; ".join(linked[:8]) if linked else "") + (" | rejected: " + "; ".join(wrong[:4]) if wrong else ""))
    return True, msg
