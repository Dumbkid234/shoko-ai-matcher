"""Shoko Groups doctor: Shokofin turns Shoko groups into Jellyfin collections, so keep them sensible.

Uses Shoko's own AniDB relations AND your Shoko "Auto Group Series" settings (excluded relation types,
the dissimilar-titles test, movie/OVA exclusions), so a link only counts when Shoko itself would group by
it. Shoko applies those rules once, when a series is first added; this re-applies them to the whole
library without "Recreate All Groups", and treats the groups you named yourself as deliberate.
Without readable settings it falls back to continuity links only (prequel/sequel/parent/full/side story/summary).

Checks
  move     A series sitting alone in an auto-named group whose continuity relatives all live in one
           other collection -> move it there.                                            [safe]
  gather   A franchise whose series are all alone in their own auto-named groups -> gather
           them into the group of the earliest entry.                                    [safe]
  ambiguous  A lone series related to several collections -> you choose.                 [review]
  stray    A series with no AniDB relation (of any kind) to anything else in its group.  [review]
  main     The group is represented by a film/OVA/recap instead of its first TV series
           (Shokofin uses it for the collection's poster and description).               [review]

Nothing is ever moved out of a group you named. Every applied change can be undone.
"""
import collections
import datetime
import hashlib
import json
import re
import time

from . import config, db, http_pool
from .anidata import shoko_list_all

STRONG = {"prequel", "sequel", "parentstory", "fullstory", "sidestory", "summary"}
# API relation names -> the names Shoko's grouping settings use
_REL_ALIASES = {"mainstory": "parentstory", "sharedcharacters": "character", "20": "prequel", "21": "parentstory", "22": "fullstory",
                "40": "sequel", "41": "sidestory", "42": "summary", "0": "other", "1": "samesetting", "2": "alternativesetting",
                "3": "alternativeversion", "4": "character"}
LABELS = {"allowdissimilartitleexclusion": "Dissimilar Titles", "samesetting": "Same Setting", "alternativesetting": "Alternative Setting",
          "alternativeversion": "Alternative Version", "character": "Character", "other": "Other", "movie": "Movie", "ova": "OVA",
          "prequel": "Prequel", "sequel": "Sequel", "parentstory": "Parent Story", "sidestory": "Side Story", "fullstory": "Full Story", "summary": "Summary"}
_SERIES_TYPES = {"tv", "tvseries", "web", "1", "5"}
_REVERSE = {"prequel": "sequel", "sequel": "prequel", "sidestory": "parentstory", "parentstory": "sidestory",
            "fullstory": "summary", "summary": "fullstory"}
_SECONDARY = {"alternativesetting", "alternativeversion", "samesetting", "character", "other"}
_ALL_REL = STRONG | _SECONDARY
_TITLE_NOISE = re.compile(r"[^\w\s]|\d|gekijouban|the animation|the movie", re.I)


def _norm_rel(t):
    k = str(t).replace("_", "").replace(" ", "").lower()
    return _REL_ALIASES.get(k, k)


def _titles_similar(a, b):
    """Shoko's own 'dissimilar titles' test (AutoAnimeGroupCalculator): half the words, or 40% of the shorter title."""
    ta = _TITLE_NOISE.sub("", (a or "").replace("-", " ")).split()
    tb = _TITLE_NOISE.sub("", (b or "").replace("-", " ")).split()
    matches = match_len = 0
    for x in ta:
        for y in tb:
            if x.lower() == y.lower():
                match_len += len(x)
                matches += 1
                break
    if not matches:
        return False
    shortest = min(sum(map(len, ta)), sum(map(len, tb)))
    return matches >= min(len(ta), len(tb)) // 2 or match_len >= max(1, int(shortest * 0.4))


def shoko_rules():
    """Mirror Shoko's Auto Group Series settings so suggestions agree with how Shoko groups."""
    try:
        st = http_pool.shoko_req("GET", "/api/v3/Settings", timeout=15) or {}
        ex = st.get("AutoGroupSeriesRelationExclusions")
        if isinstance(ex, list):
            ex = {str(x).replace(" ", "").lower() for x in ex}
            return {"source": "shoko", "included": _ALL_REL - ex, "dissimilar_test": "allowdissimilartitleexclusion" in ex,
                    "no_movie": "movie" in ex, "no_ova": "ova" in ex, "excluded": sorted(ex)}
    except Exception:
        pass
    return {"source": "default", "included": set(STRONG), "dissimilar_test": False, "no_movie": False, "no_ova": False, "excluded": []}
_last = {"ran_at": None, "summary": None}


def last_result():
    return dict(_last)


def _ensure_tables():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS group_fixes (fix_key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT, reason TEXT, "
                  "detail_json TEXT NOT NULL, safe INTEGER DEFAULT 0, status TEXT DEFAULT 'proposed', undo_json TEXT, "
                  "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("DROP TABLE IF EXISTS collection_plan")   # left over from the removed Collection Planner
        c.execute("CREATE TABLE IF NOT EXISTS group_feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, decision TEXT NOT NULL, note TEXT NOT NULL, "
                  "at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS group_layout (id INTEGER PRIMARY KEY, layout_json TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS group_ai (series_id INTEGER PRIMARY KEY, ctx_hash TEXT NOT NULL, verdict_json TEXT NOT NULL, "
                  "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")


def _date(v):
    """Shoko PartialDateOnly / ISO string / dict -> date (missing parts = earliest)."""
    if not v:
        return None
    try:
        if isinstance(v, dict):
            return datetime.date(int(v.get("Year") or v.get("year")), int(v.get("Month") or v.get("month") or 1), int(v.get("Day") or v.get("day") or 1))
        s = str(v)[:10]
        parts = (s.split("-") + ["1", "1"])[:3]
        return datetime.date(int(parts[0]), int(parts[1] or 1), int(parts[2] or 1))
    except (TypeError, ValueError):
        return None


def _rel_kind(t, rules=None, a=None, b=None):
    """'strong': a continuity link your Shoko settings group by (prequel/sequel/side story/...): safe to act on.
    'opinion': a link your settings allow but that is a matter of taste (alternative version = remakes/retellings,
    same/alternative setting, characters): Shoko would group by it, but only the AI review (with your preferences) decides.
    'loose': a link your settings exclude."""
    r = _norm_rel(t)
    rules = rules or {"included": STRONG, "dissimilar_test": False}
    if r not in rules["included"]:
        return "loose"
    if a and b:
        if (rules.get("no_movie") and "movie" in (a.get("type", "").lower(), b.get("type", "").lower())) or \
           (rules.get("no_ova") and "ova" in (a.get("type", "").lower(), b.get("type", "").lower())):
            return "loose"
        if rules.get("dissimilar_test") and r in _SECONDARY and not _titles_similar(a.get("title"), b.get("title")):
            return "loose"
    if r in _SECONDARY:
        return "opinion"
    if r in ("sidestory", "parentstory") and a and b:
        # Western show/season model: a side-story OVA, film or special is watched inside the show (a special),
        # but a side story that is a full series of its own (TV/web) is usually a spin-off show -> taste, AI decides
        side = b if r == "sidestory" else a
        if str(side.get("type") or "").lower() in _SERIES_TYPES:
            return "opinion"
    return "strong"


# ----------------------------------------------------------------------------------------------- load
def load():
    rules = shoko_rules()
    series = {}
    for s in shoko_list_all("/api/v3/Series"):
        ids = s.get("IDs") or {}
        if ids.get("ID"):
            series[int(ids["ID"])] = {"id": int(ids["ID"]), "aid": int(ids.get("AniDB") or 0), "name": s.get("Name") or f"Series #{ids['ID']}",
                                      "group": int(ids.get("ParentGroup") or 0), "top": int(ids.get("TopLevelGroup") or 0)}
    groups = {}
    for g in shoko_list_all("/api/v3/Group", "&topLevelOnly=false&includeEmpty=false"):
        ids = g.get("IDs") or {}
        if ids.get("ID"):
            groups[int(ids["ID"])] = {"id": int(ids["ID"]), "name": g.get("Name"), "custom": bool(g.get("HasCustomName")),
                                      "parent": ids.get("ParentGroup"), "preferred": ids.get("PreferredSeries"), "main": ids.get("MainSeries")}
    anime = {}
    try:
        for a in shoko_list_all("/api/v3/Series/AniDB", page_cap=250):
            if a.get("ShokoID"):
                anime[int(a["ID"])] = {"type": str(a.get("Type") or ""), "air": _date(a.get("AirDate")), "title": a.get("Title")}
    except Exception as ex:
        print(f"[WARN] Groups: AniDB list unavailable ({str(ex)[:80]}); main-series checks skipped")
    by_aid = {s["aid"]: sid for sid, s in series.items() if s["aid"]}
    edges = collections.defaultdict(dict)   # sid -> {other_sid: 'strong'|'loose'}
    rtypes = collections.defaultdict(dict)  # sid -> {other_sid: relation name} (for the AI reviewer)
    def add(a1, a2, t):
        s1, s2 = by_aid.get(int(a1 or 0)), by_aid.get(int(a2 or 0))
        if s1 and s2 and s1 != s2:
            rtypes[s1].setdefault(s2, _norm_rel(t))
            rtypes[s2].setdefault(s1, _REVERSE.get(_norm_rel(t), _norm_rel(t)))
            k = _rel_kind(t, rules, anime.get(int(a1)), anime.get(int(a2)))
            rank = {"strong": 3, "opinion": 2, "loose": 1}
            if rank[k] > rank.get(edges[s1].get(s2), 0):
                edges[s1][s2] = k
                edges[s2][s1] = k
    try:
        rels = shoko_list_all("/api/v3/Series/AniDB/Relations")
        for r in rels:
            add((r.get("IDs") or {}).get("AniDB"), (r.get("RelatedIDs") or {}).get("AniDB"), r.get("Type"))
    except Exception:
        # Older Shoko builds: no bulk endpoint, ask per series
        for sid in series:
            try:
                for r in http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/AniDB/Relations", timeout=10) or []:
                    add((r.get("IDs") or {}).get("AniDB"), (r.get("RelatedIDs") or {}).get("AniDB"), r.get("Type"))
            except Exception:
                pass
    load.rules = rules
    load.rtypes = rtypes
    return series, groups, anime, edges


def layout(series, groups, anime, limit=400):
    """Compact nested picture of your collections for the Debug Report: multi-entry and named groups,
    with sub-groups, member type/year, and the main series."""
    members = collections.defaultdict(list)
    for sid, s in series.items():
        members[s["group"]].append(sid)
    kids = collections.defaultdict(list)
    for gid, g in groups.items():
        if g.get("parent"):
            kids[int(g["parent"])].append(gid)

    def ent(sid):
        a = anime.get(series[sid]["aid"]) or {}
        return f"{series[sid]['name']} ({a.get('type') or '?'} {a['air'].year if a.get('air') else '?'})"

    def node(gid, depth=0):
        g = groups.get(gid) or {}
        d = {"group": g.get("name"), "id": gid, "named_by_you": bool(g.get("custom")),
             "series": [ent(x) for x in sorted(members.get(gid, []), key=lambda x: (anime.get(series[x]["aid"]) or {}).get("air") or datetime.date(9999, 1, 1))][:30]}
        if g.get("main") and int(g["main"]) in series:
            d["main"] = series[int(g["main"])]["name"]
        if kids.get(gid) and depth < 4:
            d["sub_groups"] = [node(k, depth + 1) for k in kids[gid]]
        return d

    tops = [gid for gid, g in groups.items() if not g.get("parent")]
    out = [node(g) for g in tops if len(members.get(g, [])) > 1 or kids.get(g) or (groups[g].get("custom"))]
    out.sort(key=lambda d: (d.get("group") or "").lower())
    singles = sum(1 for g in tops if len(members.get(g, [])) == 1 and not kids.get(g) and not groups[g].get("custom"))
    return {"collections": out[:limit], "collections_total": len(out), "single_series_auto_groups": singles,
            "nested_groups": sum(1 for g in groups.values() if g.get("parent"))}


# -------------------------------------------------------------------------------------------- analyse
def analyse(series, groups, anime, edges):
    members = collections.defaultdict(list)
    for sid, s in series.items():
        members[s["group"]].append(sid)
    child_groups = collections.Counter(g["parent"] for g in groups.values() if g.get("parent"))

    def lone(gid):   # an automatic single-series group: Shoko's default when it couldn't place the series
        g = groups.get(gid, {})
        return len(members.get(gid, [])) == 1 and not g.get("custom") and not child_groups.get(gid)

    def air(sid):
        a = anime.get(series[sid]["aid"]) or {}
        return a.get("air") or datetime.date(9999, 1, 1)

    def gname(gid):
        return (groups.get(gid) or {}).get("name") or f"Group #{gid}"

    fixes = []
    # Franchise components over continuity links
    seen = set()
    for start in series:
        if start in seen:
            continue
        comp, stack = [], [start]
        seen.add(start)
        while stack:
            x = stack.pop()
            comp.append(x)
            for y, k in edges.get(x, {}).items():
                if k == "strong" and y not in seen:
                    seen.add(y)
                    stack.append(y)
        if len(comp) < 2:
            continue
        orphans = [x for x in comp if lone(series[x]["group"])]
        if not orphans:
            continue
        settled = collections.Counter(series[x]["group"] for x in comp if not lone(series[x]["group"]))
        if not settled:
            # Whole franchise is scattered over lone groups: gather into the earliest entry's group
            first = min(comp, key=lambda x: (air(x), x))
            tgt = series[first]["group"]
            for x in sorted(comp, key=air):
                if x != first:
                    fixes.append(("gather", x, tgt, True, f"Same continuity as '{series[first]['name']}' (AniDB prequel/sequel/side-story links); all {len(comp)} entries are in separate groups, so gather them under the earliest one"))
            continue
        for x in orphans:
            nb_groups = collections.Counter(series[y]["group"] for y, k in edges.get(x, {}).items() if k == "strong" and not lone(series[y]["group"]))
            if not nb_groups:
                # only related to other lone series: go where the franchise mostly lives
                nb_groups = settled
            tops = {series[next(y for y in comp if series[y]['group'] == g)]["top"] for g in nb_groups}
            if len(nb_groups) == 1 or len(tops) == 1:
                tgt = nb_groups.most_common(1)[0][0]
                rel = [series[y]["name"] for y, k in edges.get(x, {}).items() if k == "strong" and series[y]["group"] == tgt][:2]
                fixes.append(("move", x, tgt, True, f"Alone in its own group, but its AniDB continuity relatives ({', '.join(rel) or 'same franchise'}) are all in '{gname(tgt)}'"))
            else:
                tgt = nb_groups.most_common(1)[0][0]
                opts = ", ".join(f"'{gname(g)}'" for g, _ in nb_groups.most_common(4))
                fixes.append(("ambiguous", x, tgt, False, f"Related by continuity to several collections ({opts}); suggested '{gname(tgt)}' (most relatives)"))

    # Misplaced: no continuity link inside its (multi-series) group, but its prequels/sequels live in another one
    # (Shoko puts a new series in the FIRST related group it finds, so crossovers and shared side stories can land wrong)
    misplaced = set()
    for gid, mem in members.items():
        if len(mem) < 2:
            continue
        for x in mem:
            e = edges.get(x, {})
            if any(k == "strong" and y in mem for y, k in e.items()):
                continue
            out_groups = collections.Counter(series[y]["group"] for y, k in e.items() if k == "strong" and y not in mem)
            if out_groups:
                tgt = out_groups.most_common(1)[0][0]
                misplaced.add(x)
                fixes.append(("misplaced", x, tgt, False, f"No continuity link to anything in '{gname(gid)}', but its prequel/sequel/side-story "
                              f"relatives are in '{gname(tgt)}'" + (f" (and {len(out_groups) - 1} other group(s))" if len(out_groups) > 1 else "")))

    # Strays: no relation of any kind to the rest of their (multi-series) group
    for gid, mem in members.items():
        if len(mem) < 2:
            continue
        for x in mem:
            if x in misplaced:
                continue
            if not any(y in mem for y in edges.get(x, {})):
                strong_elsewhere = collections.Counter(series[y]["group"] for y, k in edges.get(x, {}).items() if k == "strong")
                tgt = strong_elsewhere.most_common(1)[0][0] if strong_elsewhere else 0
                where = f"; its continuity relatives are in '{gname(tgt)}'" if tgt else "; it has no relatives in your library"
                fixes.append(("stray", x, tgt, False, f"No AniDB relation to anything else in '{gname(gid)}'{where}"))

    # Main series: first TV entry should represent the collection (unless you picked one)
    for gid, mem in members.items():
        g = groups.get(gid) or {}
        if len(mem) < 2 or g.get("preferred") or not anime:
            continue
        tv = [x for x in mem if (anime.get(series[x]["aid"]) or {}).get("type", "").lower() in ("tv", "tvseries", "1")]
        if not tv:
            continue
        best = min(tv, key=lambda x: (air(x), x))
        cur = g.get("main")
        if cur and int(cur) != best and int(cur) in series and int(cur) not in tv:
            ctype = (anime.get(series[int(cur)]["aid"]) or {}).get("type") or "non-TV entry"
            fixes.append(("main", best, gid, False, f"'{gname(gid)}' is represented by '{series[int(cur)]['name']}' ({ctype}); its first TV series '{series[best]['name']}' would give the collection the expected poster and description"))
    return fixes


# ------------------------------------------------------------------------------------------- AI review
AI_MIN_CONF = 75
AI_MAX_PER_RUN = 40
_AI_KINDS = ("ambiguous", "stray", "misplaced")
OWN = -1   # AI/target meaning "its own collection"
DEFAULT_PREFS = ("Group like Western TV: one show = one story meant to be watched in order, its series as seasons and its films, "
                 "OVAs and recaps as specials of that show. Spin-offs are SEPARATE shows: a series centred on different main characters "
                 "or its own storyline (e.g. A Certain Scientific Railgun vs A Certain Magical Index, Attack on Titan: Junior High). "
                 "Remakes, reboots and retellings are SEPARATE shows (e.g. Fullmetal Alchemist (2003) vs Brotherhood, Hunter x Hunter "
                 "1999 vs 2011). Big franchises stay split the way I named my collections (e.g. Gundam timelines). Crossovers, "
                 "parodies and chibi spin-offs stay separate.")


def preferences():
    return (db.get_setting("group_preferences", "") or "").strip() or DEFAULT_PREFS


def _lone_fn(series, groups):
    members = collections.Counter(s["group"] for s in series.values())
    kids = collections.Counter(int(g["parent"]) for g in groups.values() if g.get("parent"))
    return lambda gid: members.get(gid, 0) == 1 and not (groups.get(gid) or {}).get("custom") and not kids.get(gid)


def _ai_candidates(series, groups, anime, edges, fixes):
    """Cases the rules can't settle -> {sid: (kind, [candidate group ids], why, split)} where split is False or the
    series ids that would leave together as their own show:
    review rows; lone series tied only by 'opinion'/excluded relations; series sharing an auto group only through
    such relations (e.g. a remake grouped with the original); later entries sharing a TVDB show with another collection."""
    lone = _lone_fn(series, groups)
    rt = getattr(load, "rtypes", {}) or {}
    members = collections.defaultdict(set)
    for x, s in series.items():
        members[s["group"]].add(x)

    def air(x):
        return (anime.get(series[x]["aid"]) or {}).get("air") or datetime.date(9999, 1, 1)

    def rels(x, ys):
        return ", ".join(sorted({LABELS.get(rt.get(x, {}).get(y), "related") for y in ys}))
    out = {}
    for kind, sid, tgt, safe, reason in fixes:
        if kind in _AI_KINDS:
            cands = {series[y]["group"] for y in edges.get(sid, {})} | ({tgt} if tgt else set())
            out[sid] = (kind, cands, reason, [sid] if kind in ("stray", "misplaced") else False)
    handled = {sid for k, sid, *_ in fixes if k in ("gather", "move")}
    for sid, s in series.items():
        if sid in out or sid in handled:
            continue
        e = edges.get(sid, {})
        if any(k == "strong" for k in e.values()):
            continue   # continuity is settled by the rules
        if lone(s["group"]):
            soft = [y for y in e if series[y]["group"] != s["group"]]
            if not soft:
                continue
            # two lone halves of a remake pair: ask once, about the later one
            if all(lone(series[y]["group"]) for y in soft) and all(air(sid) < air(y) for y in soft):
                continue
            out[sid] = ("loose", {series[y]["group"] for y in soft},
                        f"A show of its own; related to other shows only by {rels(sid, soft)} (a matter of preference, not continuity)", False)
    # Auto groups holding more than one story (Shoko joined them through a taste link: a spin-off show with
    # its own seasons, or a remake): every strand that isn't the group's main story may become its own show.
    for gid, mem in members.items():
        g = groups.get(gid) or {}
        if len(mem) < 2 or g.get("custom"):
            continue
        comps, seen = [], set()
        for x in sorted(mem, key=lambda y: (air(y), y)):
            if x in seen:
                continue
            comp, stack = [], [x]
            seen.add(x)
            while stack:
                y = stack.pop()
                comp.append(y)
                for z, k in edges.get(y, {}).items():
                    if k == "strong" and z in mem and z not in seen:
                        seen.add(z)
                        stack.append(z)
            comps.append(sorted(comp, key=lambda y: (air(y), y)))
        if len(comps) < 2:
            continue
        main_sid = int(g.get("preferred") or g.get("main") or 0)
        core = next((c for c in comps if main_sid in c), None) or max(comps, key=lambda c: (len(c), -air(c[0]).toordinal()))
        for comp in comps:
            first = comp[0]
            if comp is core or first in out or first in handled:
                continue
            links = [y for x in comp for y in edges.get(x, {}) if y in mem and y not in comp]
            if not links:
                continue   # no relation at all: the stray rule already flags it
            elsewhere = {series[y]["group"] for x in comp for y in edges.get(x, {}) if y not in mem}
            strand = f" together with its own {len(comp) - 1} follow-up(s)" if len(comp) > 1 else ""
            out[first] = ("split", elsewhere, f"Shares '{g.get('name')}' with {series[core[0]]['name']} only through "
                          f"{rels(first, [y for y in edges.get(first, {}) if y in mem and y not in comp]) or 'a related entry'}{strand} "
                          f"(a spin-off or remake inside another show?)", comp)
    try:
        from .anidata import kometa_index
        kom = kometa_index()["by_aid"]
        by_tvdb = collections.defaultdict(set)
        for sid, s in series.items():
            tv = (kom.get(s["aid"]) or {}).get("tvdb_id")
            if tv:
                by_tvdb[tv].add(sid)
        for tv, sids in by_tvdb.items():
            if len({series[x]["group"] for x in sids}) < 2:
                continue
            first = min(sids, key=lambda y: (air(y), y))
            for x in sids:
                if x == first or x in out or x in handled or not lone(series[x]["group"]):
                    continue
                others = {series[y]["group"] for y in sids if series[y]["group"] != series[x]["group"]}
                out[x] = ("tvdb", others, f"Sonarr/TVDB treats it as part of the same show (TVDB #{tv}) as entries in another collection", False)
        # One group, several TVDB shows: Western TV (TVDB/Sonarr) lists them as different shows, so the group may
        # hold a spin-off, sequel series with a new lead, remake or plain mismatch. Films/OVAs ride with their TVDB show.
        for gid, mem in members.items():
            g = groups.get(gid) or {}
            if len(mem) < 2 or g.get("custom"):
                continue
            mem = {x for x in mem if x not in out}   # already flagged (misplaced/stray): judged on their own
            tv_of = {x: (kom.get(series[x]["aid"]) or {}).get("tvdb_id") for x in mem}
            shows = collections.defaultdict(list)
            for x in sorted(mem, key=lambda y: (air(y), y)):
                if tv_of[x]:
                    shows[tv_of[x]].append(x)
            series_shows = {tv for tv, xs in shows.items()
                            if any(str((anime.get(series[x]["aid"]) or {}).get("type") or "").lower() in _SERIES_TYPES for x in xs)}
            if len(series_shows) < 2:
                continue
            main_sid = int(g.get("preferred") or g.get("main") or 0)
            core = tv_of.get(main_sid) if tv_of.get(main_sid) in series_shows else min(series_shows, key=lambda tv: (air(shows[tv][0]), tv))
            for tv in series_shows - {core}:
                cl = shows[tv]
                if cl[0] in out or cl[0] in handled:
                    continue
                elsewhere = {series[y]["group"] for x in cl for y in edges.get(x, {}) if y not in mem}
                out[cl[0]] = ("tvdb_split", elsewhere, f"'{g.get('name')}' holds {len(series_shows)} different TVDB shows; this one (TVDB #{tv}"
                              + (f", with {', '.join(series[x]['name'] for x in cl[1:3])}" if len(cl) > 1 else "")
                              + f") is listed separately from {series[shows[core][0]]['name']} (TVDB #{core}): spin-off, new-lead sequel, remake or mismatch?", cl)
    except Exception as ex:
        print(f"[WARN] Groups AI: Kometa index unavailable ({str(ex)[:80]})")
    res = {}
    for sid, (k, c, why, split) in out.items():
        c = sorted(c - {series[sid]["group"], 0})
        if c or split:
            res[sid] = (k, c, why, split)
    return res


def _ctx_hash(sid, cur, cands):
    return hashlib.sha1(json.dumps([sid, cur, cands, preferences()]).encode()).hexdigest()[:16]


def _feedback_examples(limit=15):
    with db.db_conn() as c:
        return [f"{r['decision']}: {r['note']}" for r in c.execute("SELECT decision, note FROM group_feedback ORDER BY id DESC LIMIT ?", (limit,))]


def _record_feedback(detail, decision):
    """Remember what you did with an AI suggestion so later reviews follow your taste."""
    ai = (detail or {}).get("ai")
    if not ai:
        return
    tgt = "its own show" if detail.get("own") else f"'{detail.get('to_name')}'"
    note = f"moving '{detail.get('series')}' from '{detail.get('from_name')}' into {tgt}"
    with db.db_conn() as c:
        c.execute("INSERT INTO group_feedback (decision, note) VALUES (?, ?)", (decision, note[:300]))


def _research(sid, series, groups, anime, edges, cache):
    """What the model reads besides relations: AniList blurb/genres, and web snippets when SearXNG is configured."""
    out = {}
    s = series[sid]
    try:
        from .anidata import kometa_index, anilist_fetch, anilist_title
        kom = kometa_index()
        al = (kom["by_aid"].get(s["aid"]) or {}).get("anilist_id")
        if al:
            m = anilist_fetch([al]).get(al) or {}
            out["anilist"] = {"title": anilist_title(m), "format": m.get("format"), "genres": m.get("genres"),
                              "about": re.sub(r"<[^>]+>|\s+", " ", m.get("description") or "")[:420]}
            by_aid = {v["aid"]: k for k, v in series.items()}
            lst = []
            for e in ((m.get("relations") or {}).get("edges") or [])[:20]:
                for aid in kom["aid_by_anilist"].get(int((e.get("node") or {}).get("id") or 0), []):
                    y = by_aid.get(aid)
                    if y and y != sid:
                        lst.append(f"{e.get('relationType')}: {series[y]['name']} (in '{(groups.get(series[y]['group']) or {}).get('name')}')")
            out["anilist_relations"] = lst[:12]
    except Exception:
        pass
    if config.SEARXNG_URL:
        from . import clients
        rel = sorted(edges.get(sid, {}), key=lambda y: {"strong": 0, "opinion": 1}.get(edges[sid][y], 2))
        other = series[rel[0]]["name"] if rel else ""
        q = f"{s['name']} {other} remake or sequel same story watch order".strip()
        hits = [h for h in clients.searxng_search(q, cache=cache) if not h.get("error")][:4]
        if hits:
            out["web"] = [f"{h['title']}: {h['snippet']}" for h in hits]
    return out


def _ai_context(sid, kind, cands, why, may_split, series, groups, anime, edges, cache=None):
    members = collections.defaultdict(list)
    for x, s in series.items():
        members[s["group"]].append(x)
    rt = getattr(load, "rtypes", {}) or {}

    def ent(x):
        a = anime.get(series[x]["aid"]) or {}
        return f"{series[x]['name']} [{a.get('type') or '?'}, {a['air'].year if a.get('air') else '?'}]"

    def gdesc(gid):
        g = groups.get(gid) or {}
        mem = sorted(members.get(gid, []), key=lambda x: (anime.get(series[x]["aid"]) or {}).get("air") or datetime.date(9999, 1, 1))
        return {"group_id": gid, "name": g.get("name"), "named_by_user": bool(g.get("custom")),
                "entries": [ent(x) for x in mem[:14]] + ([f"... +{len(mem) - 14} more"] if len(mem) > 14 else [])}
    s = series[sid]
    rels = [f"{LABELS.get(rt.get(sid, {}).get(y), 'Related')}: {ent(y)} (in '{(groups.get(series[y]['group']) or {}).get('name')}')" for y in edges.get(sid, {})][:16]
    ctx = {"series": ent(sid), "why_asked": why, "current_collection": gdesc(s["group"]), "anidb_relations": rels,
           "candidates": [gdesc(g) for g in cands[:5]], "may_split": bool(may_split)}
    if may_split and len(may_split) > 1:
        ctx["would_split_together"] = [ent(x) for x in may_split]
    ctx.update(_research(sid, series, groups, anime, edges, cache))
    return ctx


def _ask_llm(ctx):
    past = _feedback_examples()
    opts = '"move" (into a candidate group_id)' + (', "own" (make it a separate show of its own)' if ctx.get("may_split") else "") + ', or "keep"'
    prompt = (
        "You organise an anime library like Western TV. Each Shoko group becomes one Jellyfin show via Shokofin: its series are the "
        "seasons and its films/OVAs are specials. Put a series in a show only if it is part of that story's watch order; spin-offs "
        "(different main characters / own storyline), remakes and crossovers are separate shows.\n"
        "Grouping is partly taste: follow THE OWNER'S PREFERENCES and their past decisions over relation data.\n"
        f"OWNER'S PREFERENCES: {preferences()[:1200]}\n"
        + (f"OWNER'S PAST DECISIONS ON YOUR SUGGESTIONS: {json.dumps(past, ensure_ascii=False)[:1200]}\n" if past else "")
        + "Use the relations, AniList blurb and web snippets to tell continuity (sequel, side story, film of the same story) "
        "from remakes/reboots/retellings, alternate timelines, crossovers and parodies. Prefer 'keep' when unsure.\n"
        f"DATA: {json.dumps(ctx, ensure_ascii=False)[:5500]}\n"
        f"Choose {opts}.\n"
        'Respond ONLY with JSON: {"action": "move"|"own"|"keep", "target_group_id": <candidate group_id or 0>, "confidence": 0-100, "reason": "1 short sentence"}'
    )
    from . import clients
    clients.wait_for_vram_budget()
    resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
        "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m", "format": "json",
        "options": {"temperature": 0.05, "num_ctx": config.LLM_NUM_CTX, "num_predict": 200},
        "messages": [{"role": "user", "content": prompt}]}, timeout=120)
    txt = ((resp or {}).get("message") or {}).get("content") or ""
    i = txt.find("{")
    j, _ = json.JSONDecoder().raw_decode(txt, i if i >= 0 else 0)
    return {"action": str(j.get("action") or "keep").lower(), "target": int(j.get("target_group_id") or 0),
            "confidence": max(0, min(100, int(j.get("confidence") or 0))), "reason": str(j.get("reason") or "")[:240]}


def ai_review():
    """Ask the LLM about the cases the rules can't settle. Verdicts are cached per series, layout and
    preferences, and shown as suggestions you apply yourself (never applied by Auto-Sort)."""
    _ensure_tables()
    config.set_state(progress="Shoko Groups AI: reading series, groups and relations...")
    series, groups, anime, edges = load()
    cands = _ai_candidates(series, groups, anime, edges, analyse(series, groups, anime, edges))
    with db.db_conn() as c:
        cache = {r["series_id"]: r["ctx_hash"] for r in c.execute("SELECT series_id, ctx_hash FROM group_ai")}
    pending = [(sid, v) for sid, v in cands.items() if cache.get(sid) != _ctx_hash(sid, series[sid]["group"], v[1])]
    todo = pending[:AI_MAX_PER_RUN]
    asked = failed = 0
    from . import clients
    rc = clients.ScanCache()
    try:
        for n, (sid, (kind, cl, why, may_split)) in enumerate(todo, 1):
            config.set_state(progress=f"Shoko Groups AI: {n}/{len(todo)} {series[sid]['name'][:60]}")
            try:
                v = _ask_llm(_ai_context(sid, kind, cl, why, may_split, series, groups, anime, edges, rc))
                if v["action"] == "move" and v["target"] not in cl:
                    v.update(action="keep", note="model picked a group outside the candidates; ignored")
                if v["action"] == "own" and not may_split:
                    v.update(action="keep", note="split not offered for this case; ignored")
                if v["action"] not in ("move", "own"):
                    v["action"] = "keep"
                v["kind"] = kind
                with db.db_conn() as c:
                    c.execute("INSERT OR REPLACE INTO group_ai (series_id, ctx_hash, verdict_json, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                              (sid, _ctx_hash(sid, series[sid]["group"], cl), json.dumps(v)))
                asked += 1
            except Exception as ex:
                failed += 1
                print(f"[WARN] Groups AI: {series[sid]['name']}: {str(ex)[:120]}")
    finally:
        clients.unload_ollama()
    ok, summary = check()
    left = len(pending) - len(todo)
    msg = f"AI reviewed {asked} case(s)" + (f", {failed} failed" if failed else "") + (f", {left} more next run" if left else "") + f". {summary}"
    config.diag_log("GROUPS", msg)
    return ok, msg


def _ai_verdicts(series, cands):
    """Cached verdicts that still match the current layout and preferences."""
    with db.db_conn() as c:
        rows = {r["series_id"]: r for r in c.execute("SELECT series_id, ctx_hash, verdict_json FROM group_ai")}
    out = {}
    for sid, (kind, cl, why, _split) in cands.items():
        r = rows.get(sid)
        if r and r["ctx_hash"] == _ctx_hash(sid, series[sid]["group"], cl):
            out[sid] = json.loads(r["verdict_json"])
    return out


def check():
    """Analyse Shoko groups and store proposals. Returns (ok, summary)."""
    t0 = time.time()
    _ensure_tables()
    config.set_state(progress="Shoko Groups: reading series, groups and AniDB relations...")
    series, groups, anime, edges = load()
    fixes = analyse(series, groups, anime, edges)
    cands = _ai_candidates(series, groups, anime, edges, fixes)
    verdicts = _ai_verdicts(series, cands)
    rows, n_ai = [], 0

    def detail_of(sid, tgt, cluster=None):
        s = series[sid]
        d = {"series_id": sid, "series": s["name"], "from_group": s["group"], "from_name": (groups.get(s["group"]) or {}).get("name"),
             "to_group": tgt, "to_name": (groups.get(tgt) or {}).get("name")}
        if tgt == OWN:
            d.update(to_group=0, own=True, to_name="its own show")
            if cluster and len(cluster) > 1:
                d.update(cluster_ids=list(cluster), cluster=[series[x]["name"] for x in cluster], to_name=f"its own show ({len(cluster)} entries)")
        return d
    for kind, sid, tgt, safe, reason in fixes:
        detail = detail_of(sid, tgt)
        v = verdicts.get(sid) if kind in _AI_KINDS else None
        if v:
            if v["action"] in ("move", "own") and v["confidence"] >= AI_MIN_CONF:
                detail = detail_of(sid, v["target"] if v["action"] == "move" else OWN, (cands.get(sid) or (0, 0, 0, None))[3])
            detail["ai"] = v
        key = f"{kind}:{sid}" if kind != "main" else f"main:{tgt}"
        rows.append((key, kind, series[sid]["name"], reason, json.dumps(detail, ensure_ascii=False), 1 if safe else 0))
    # AI-only suggestions: cases no rule flagged, where the model is confident it belongs elsewhere
    for sid, v in verdicts.items():
        kind, cl, why, split = cands[sid]
        if kind in _AI_KINDS or v["action"] not in ("move", "own") or v["confidence"] < AI_MIN_CONF:
            continue
        detail = detail_of(sid, v["target"] if v["action"] == "move" else OWN, split)
        detail["ai"] = v
        rows.append((f"ai:{sid}", "ai_split" if v["action"] == "own" else "ai", series[sid]["name"], why, json.dumps(detail, ensure_ascii=False), 0))
        n_ai += 1
    with db.db_conn() as c:
        dismissed = {r["fix_key"] for r in c.execute("SELECT fix_key FROM group_fixes WHERE status='dismissed'")}
        c.execute("DELETE FROM group_fixes WHERE status='proposed'")
        c.executemany("INSERT OR IGNORE INTO group_fixes (fix_key, kind, title, reason, detail_json, safe, status) VALUES (?, ?, ?, ?, ?, ?, 'proposed')",
                      [r for r in rows if r[0] not in dismissed])
    n_safe = sum(1 for r in rows if r[5] and r[0] not in dismissed)
    rules = getattr(load, "rules", {}) or {}
    labels = LABELS
    rule_txt = ("using your Shoko grouping settings (excluding " + ", ".join(labels.get(x, x) for x in rules.get("excluded") or []) + ")") if rules.get("source") == "shoko" \
        else "using default continuity rules (Shoko settings not readable)"
    summary = (f"Shoko Groups: {len(series)} series in {len(groups)} groups checked in {round(time.time() - t0)}s {rule_txt}: "
               f"{len(rows)} suggestion(s), {n_safe} safe to apply automatically"
               + (f", {n_ai} from AI review" if n_ai else "") + (f"; {len(cands) - len(verdicts)} case(s) waiting for AI Review" if len(cands) > len(verdicts) else ""))
    try:
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO group_layout (id, layout_json) VALUES (1, ?)", (json.dumps(layout(series, groups, anime), ensure_ascii=False, default=str),))
    except Exception as ex:
        print(f"[WARN] Groups layout snapshot failed: {str(ex)[:100]}")
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary)
    config.diag_log("GROUPS", summary)
    config.set_state(progress=summary)
    return True, summary


def layout_snapshot():
    _ensure_tables()
    with db.db_conn() as c:
        r = c.execute("SELECT layout_json FROM group_layout WHERE id=1").fetchone()
    return json.loads(r["layout_json"]) if r else None


def fix_rows(limit=1000):
    _ensure_tables()
    with db.db_conn() as c:
        return [dict(r, detail=json.loads(r["detail_json"])) for r in c.execute(
            "SELECT * FROM group_fixes WHERE status IN ('proposed','applied') ORDER BY status DESC, safe DESC, kind, title LIMIT ?", (int(limit),))]


# --------------------------------------------------------------------------------------------- actions
def _move(sid, gid):
    http_pool.shoko_req("PATCH", f"/api/v3/Series/{int(sid)}/Move/{int(gid)}", timeout=30)


def apply_fix(fix_key):
    _ensure_tables()
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM group_fixes WHERE fix_key=? AND status='proposed'", (fix_key,)).fetchone()
    if not r:
        return False, "Suggestion not found (already applied or dismissed)"
    d = json.loads(r["detail_json"])
    if r["kind"] == "main":
        # PUT with only PreferredSeriesID: Shoko merges it with the existing group (name, members unchanged)
        http_pool.shoko_req("PUT", f"/api/v3/Group/{int(d['to_group'])}", payload={"PreferredSeriesID": int(d["series_id"])}, timeout=30)
        undo = {"op": "preferred", "group": d["to_group"]}
        msg = f"'{d['to_name']}' is now represented by '{d['series']}'"
    elif d.get("own"):
        # a fresh group holding just this series (Shoko takes it out of its old group)
        ids = [int(x) for x in (d.get("cluster_ids") or [d["series_id"]])]
        http_pool.shoko_req("POST", "/api/v3/Group", payload={"SeriesIDs": ids}, timeout=30)
        undo = {"op": "move", "series": d["series_id"], "group": d["from_group"], "also": ids[1:] if len(ids) > 1 else []}
        msg = f"'{d['series']}'" + (f" and {len(ids) - 1} follow-up(s)" if len(ids) > 1 else "") + f" now form their own show (was in '{d['from_name']}')"
    else:
        if not d.get("to_group"):
            return False, "No target group: move it by hand in Shoko"
        _move(d["series_id"], d["to_group"])
        undo = {"op": "move", "series": d["series_id"], "group": d["from_group"]}
        msg = f"Moved '{d['series']}' into '{d['to_name']}'"
    _record_feedback(d, "accepted")
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='applied', undo_json=?, updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (json.dumps(undo), fix_key))
    config.diag_log("GROUPS", msg)
    return True, msg


def undo_fix(fix_key):
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM group_fixes WHERE fix_key=? AND status='applied'", (fix_key,)).fetchone()
    if not r:
        return False, "Nothing to undo"
    u, d = json.loads(r["undo_json"] or "{}"), json.loads(r["detail_json"])
    if u.get("op") == "preferred":
        http_pool.shoko_req("PUT", f"/api/v3/Group/{int(u['group'])}", payload={"PreferredSeriesID": 0}, timeout=30)
        msg = f"'{d['to_name']}' is back to Shoko's automatic main series"
    else:
        try:
            http_pool.shoko_req("GET", f"/api/v3/Group/{int(u['group'])}", timeout=10)
            for x in [u["series"]] + list(u.get("also") or []):
                _move(x, u["group"])
            msg = f"Moved '{d['series']}'" + (f" and {len(u['also'])} follow-up(s)" if u.get("also") else "") + f" back to '{d['from_name']}'"
        except Exception:
            # Its old group was removed when it emptied: give them a fresh one
            http_pool.shoko_req("POST", "/api/v3/Group", payload={"SeriesIDs": [int(x) for x in [u["series"]] + list(u.get("also") or [])]}, timeout=30)
            msg = f"Moved '{d['series']}' back into a group of its own"
    _record_feedback(d, "rejected (undone after applying)")
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='undone', updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (fix_key,))
    config.diag_log("GROUPS", msg)
    return True, msg


def dismiss_fix(fix_key):
    with db.db_conn() as c:
        r = c.execute("SELECT detail_json FROM group_fixes WHERE fix_key=? AND status='proposed'", (fix_key,)).fetchone()
    if r:
        _record_feedback(json.loads(r["detail_json"]), "rejected")
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (fix_key,))
    return True, "Dismissed: it won't be suggested again"


def apply_all_safe():
    with db.db_conn() as c:
        keys = [r["fix_key"] for r in c.execute("SELECT fix_key FROM group_fixes WHERE status='proposed' AND safe=1 ORDER BY kind, title")]
    done, failed = 0, 0
    for k in keys:
        try:
            ok, _ = apply_fix(k)
            done += int(ok)
        except Exception as ex:
            failed += 1
            print(f"[WARN] Group fix {k} failed: {str(ex)[:120]}")
    return True, f"Applied {done} safe group fix(es)" + (f", {failed} failed" if failed else "")


def auto_sort():
    """Scheduled: check, then apply only the safe moves (when the setting is on)."""
    if db.get_setting("auto_sort_groups", "false").lower() != "true":
        return True, "Auto-sort is off"
    check()
    return apply_all_safe()
