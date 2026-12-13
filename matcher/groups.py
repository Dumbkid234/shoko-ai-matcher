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
import json
import re
import time

from . import config, db, http_pool
from .collection import shoko_list_all

STRONG = {"prequel", "sequel", "parentstory", "fullstory", "sidestory", "summary"}
# API relation names -> the names Shoko's grouping settings use
_REL_ALIASES = {"mainstory": "parentstory", "sharedcharacters": "character", "20": "prequel", "21": "parentstory", "22": "fullstory",
                "40": "sequel", "41": "sidestory", "42": "summary", "0": "other", "1": "samesetting", "2": "alternativesetting",
                "3": "alternativeversion", "4": "character"}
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
    """'strong' when Shoko's own grouping rules would join the two series, else 'loose'."""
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
    def add(a1, a2, t):
        s1, s2 = by_aid.get(int(a1 or 0)), by_aid.get(int(a2 or 0))
        if s1 and s2 and s1 != s2:
            k = _rel_kind(t, rules, anime.get(int(a1)), anime.get(int(a2)))
            if edges[s1].get(s2) != "strong":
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
    return series, groups, anime, edges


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

    # Strays: no relation of any kind to the rest of their (multi-series) group
    for gid, mem in members.items():
        if len(mem) < 2:
            continue
        for x in mem:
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


def check():
    """Analyse Shoko groups and store proposals. Returns (ok, summary)."""
    t0 = time.time()
    _ensure_tables()
    config.set_state(progress="Shoko Groups: reading series, groups and AniDB relations...")
    series, groups, anime, edges = load()
    fixes = analyse(series, groups, anime, edges)
    rows = []
    for kind, sid, tgt, safe, reason in fixes:
        s = series[sid]
        detail = {"series_id": sid, "series": s["name"], "from_group": s["group"], "from_name": (groups.get(s["group"]) or {}).get("name"),
                  "to_group": tgt, "to_name": (groups.get(tgt) or {}).get("name")}
        key = f"{kind}:{sid}" if kind != "main" else f"main:{tgt}"
        rows.append((key, kind, s["name"], reason, json.dumps(detail, ensure_ascii=False), 1 if safe else 0))
    with db.db_conn() as c:
        dismissed = {r["fix_key"] for r in c.execute("SELECT fix_key FROM group_fixes WHERE status='dismissed'")}
        c.execute("DELETE FROM group_fixes WHERE status='proposed'")
        c.executemany("INSERT OR IGNORE INTO group_fixes (fix_key, kind, title, reason, detail_json, safe, status) VALUES (?, ?, ?, ?, ?, ?, 'proposed')",
                      [r for r in rows if r[0] not in dismissed])
    n_safe = sum(1 for r in rows if r[5] and r[0] not in dismissed)
    rules = getattr(load, "rules", {}) or {}
    labels = {"allowdissimilartitleexclusion": "Dissimilar Titles", "samesetting": "Same Setting", "alternativesetting": "Alternative Setting",
              "alternativeversion": "Alternative Version", "character": "Character", "other": "Other", "movie": "Movie", "ova": "OVA",
              "prequel": "Prequel", "sequel": "Sequel", "parentstory": "Parent Story", "sidestory": "Side Story", "fullstory": "Full Story", "summary": "Summary"}
    rule_txt = ("using your Shoko grouping settings (excluding " + ", ".join(labels.get(x, x) for x in rules.get("excluded") or []) + ")") if rules.get("source") == "shoko" \
        else "using default continuity rules (Shoko settings not readable)"
    summary = (f"Shoko Groups: {len(series)} series in {len(groups)} groups checked in {round(time.time() - t0)}s {rule_txt}: "
               f"{len(rows)} suggestion(s), {n_safe} safe to apply automatically")
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary)
    config.diag_log("GROUPS", summary)
    config.set_state(progress=summary)
    return True, summary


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
    else:
        if not d.get("to_group"):
            return False, "No target group: move it by hand in Shoko"
        _move(d["series_id"], d["to_group"])
        undo = {"op": "move", "series": d["series_id"], "group": d["from_group"]}
        msg = f"Moved '{d['series']}' into '{d['to_name']}'"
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
            _move(u["series"], u["group"])
            msg = f"Moved '{d['series']}' back to '{d['from_name']}'"
        except Exception:
            # Its old single-series group was removed when it emptied: give it a fresh one
            http_pool.shoko_req("POST", "/api/v3/Group", payload={"SeriesIDs": [int(u["series"])]}, timeout=30)
            msg = f"Moved '{d['series']}' back into a group of its own"
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='undone', updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (fix_key,))
    config.diag_log("GROUPS", msg)
    return True, msg


def dismiss_fix(fix_key):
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
