"""Shoko Groups doctor: Shokofin turns each Shoko group into a Jellyfin show, so keep them sensible.

Model: Western TV. One show = one story watched in order; its series are seasons, its films/OVAs/recaps
are specials. Spin-offs, remakes and crossovers are shows of their own. What counts as "one story" is
partly taste, so the rules only act on hard evidence and everything else goes to review (rule- or AI-made),
shaped by your preferences, per-collection notes, locks, pins and what you applied, dismissed or undid.

Evidence used
  * AniDB relations from Shoko, filtered by your Shoko "Auto Group Series" settings. Chains through entries
    you don't own count too (season 2 -> film you don't have -> season 3 is still continuity).
  * AniList relations (second source; explicit SPIN_OFF), TVDB show/season from the anime-ids list
    (how Western TV/Sonarr splits shows), Shoko's own title-similarity test.

Checks
  move       A series alone in an auto group whose continuity relatives all live in one collection.  [safe]
  gather     A franchise scattered over solo auto groups -> gather under the earliest entry.         [safe]
  ambiguous  A lone series related by continuity to several collections.                            [review]
  misplaced  Nothing ties it to its group, but its prequels/sequels live in another one.            [review]
  stray      Nothing at all ties it to its (automatic) group. Never flagged in groups you named:
             a named collection may be themed on purpose ("Alternate Universes").               [review]
  main       The show is represented by a film/special/music video instead of a main entry of the
             same story (Shokofin uses it for poster and description).                         [review]
  AI review  Taste cases: spin-offs, remakes, strands sharing a group, several TVDB shows in one group;
             or a whole collection at once (season / special / separate show / wrong show).     [review]

Nothing is ever done to a locked collection or a pinned series. Every applied change can be undone.
"""
import collections
import datetime
import hashlib
import json
import re
import unicodedata
import time
import urllib.parse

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
_MAIN_WORTHY = {"tv", "tvseries", "web", "ova", "1", "5", "2"}          # can represent a show
_REVERSE = {"prequel": "sequel", "sequel": "prequel", "sidestory": "parentstory", "parentstory": "sidestory",
            "fullstory": "summary", "summary": "fullstory"}
_SECONDARY = {"alternativesetting", "alternativeversion", "samesetting", "character", "other"}
_ALL_REL = STRONG | _SECONDARY
_TITLE_NOISE = re.compile(r"[^\w\s]|\d|gekijouban|the animation|the movie", re.I)
_RANK = {"strong": 3, "opinion": 2, "loose": 1}
# What a link between two entries means for a Western show/season layout (low = same show). The owner's rules:
#   continuity  prequel/sequel/side-story film...      -> same show
#   samecast    'Horimiya: The Missing Pieces' style   -> same show (title continues the show's title, same TVDB show)
#   film        film/OVA/special tied by any non-remake -> special of that show (spin-off films go to the main show)
#   universe    AniDB 'same setting'                   -> asked: same show only when the leads carry on
#   newshow     TV sequel TVDB lists as its own show   -> taste: asked (Fate/Zero, Boruto)
#   spinoff     side-story series with another cast    -> own show (rule)
#   remake      'alternative version'                  -> own show (rule), unless the collection keeps versions together
#   altuniverse 'alternative setting'                  -> own show (rule)
#   crossover   'character'/'other' between series     -> own show (rule)
#   setting     'same setting' with no shared title    -> taste: asked (often only the same author or a cameo)
_CAT_ORDER = {"continuity": 0, "samecast": 1, "film": 2, "universe": 3, "newshow": 4, "setting": 4, "spinoff": 5, "remake": 6, "altuniverse": 7, "crossover": 8}
_AL_CAT = {"SPIN_OFF": "spinoff", "ALTERNATIVE": "remake", "CHARACTER": "crossover", "OTHER": "crossover"}
_CAT_TXT = {"spinoff": "spin-off series are separate shows (their films go in the main show)", "remake": "remakes and alternate versions are separate shows",
            "altuniverse": "alternate universes are separate shows", "crossover": "crossovers and parodies stay separate",
            "universe": "one show per universe", "samecast": "same-cast continuations are the same show", "film": "films and specials go in their show",
            "setting": "same world with a different story and cast = separate shows"}
RULES = {"spinoff": "group_rule_spinoffs", "remake": "group_rule_remakes", "crossover": "group_rule_crossovers",
         "altuniverse": "group_rule_crossovers", "universe": "group_rule_universe"}
_SEPARATE = ("spinoff", "remake", "altuniverse", "crossover", "setting")
_FILMISH = {"movie", "ova", "tvspecial", "musicvideo", "other", "2", "3", "4"}


def _rel_cat(r, k):
    if r == "alternativeversion":
        return "remake"
    if r == "alternativesetting":
        return "altuniverse"
    if r == "samesetting":
        return "universe"
    if r in _SECONDARY:
        return "crossover"
    if r in ("sidestory", "parentstory") and k == "opinion":
        return "spinoff"
    return "continuity"


def _worst(*cats):
    return max(cats, key=lambda c: _CAT_ORDER.get(c, 0))


def hard_rules():
    """Your taste rules the AI can't overrule (default on)."""
    return {cat: db.get_setting(key, "true").lower() != "false" for cat, key in RULES.items()}


def verdict(cat, rules, versions_together=False):
    """What the owner's rules say about a link: 'together', 'separate' or 'ask' (taste: AI decides)."""
    if cat in ("continuity", "samecast", "film", "tvdb"):
        return "together"
    if cat == "setting":
        return "separate"   # same world, different story and cast: your answer (Burn the Witch, The Night Is Short, Mononoke)
    if cat == "universe":
        return "ask"   # titles match but casts may not (Garo yes, Macross/White Album 2/Wagnaria no): the AI decides with your past calls
    if cat == "remake" and versions_together:
        return "together"
    if cat in _SEPARATE:
        return "separate" if rules.get(cat) else "ask"
    return "ask"


def rules_text(rules=None):
    """The owner's structural rules in words, for the AI."""
    rules = rules or hard_rules()
    parts = ["Same-cast continuations (even when AniDB calls them side stories) and every film/OVA/special of a show belong in that show",
             "a shared world with a different story and cast is NOT enough: Burn the Witch vs Bleach, A.D. Police vs Bubblegum Crisis, "
             "White Album 2 vs White Album, Blood+ vs Blood: The Last Vampire, Durarara!! vs Baccano! are separate shows"]
    if rules.get("universe"):
        parts.append("one brand is NOT one show: every TV series with its own leads is its own show with its own films and OVAs, even in one "
                     "timeline (Macross 1982, Plus, II, 7, Frontier and Delta; the Gundam series); when unsure, keep them separate")
    parts.append(WATCH_ORDER)
    if rules.get("spinoff"):
        parts.append("spin-off SERIES are their own show even when the lead returns (Konosuba: An Explosion, Mononoke, Railgun vs Index, "
                     "My Hero Academia: Vigilantes), but spin-off FILMS go in the main show")
    if rules.get("remake"):
        parts.append("remakes and alternate versions are their own show (Kanon 2002 vs 2006, FMA vs Brotherhood) unless the collection is marked 'keep versions together' (e.g. Fate/stay night routes)")
    if rules.get("crossover"):
        parts.append("alternate universes, parodies and crossovers are their own show")
    return "; ".join(parts) + "."


_VS = re.compile(r"\bvs\.?\s|\s\u00d7\s", re.I)
_NORM = re.compile(r"\(\d{4}\)|[^\w\s]")


def _norm_title(t):
    t = _NORM.sub(" ", (t or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    return t[4:] if t.startswith("the ") else t


_AL_KIND = {"SEQUEL": "strong", "PREQUEL": "strong", "SUMMARY": "strong", "COMPILATION": "strong", "CONTAINS": "strong",
            "PARENT": "strong", "SIDE_STORY": "strong", "SPIN_OFF": "opinion", "ALTERNATIVE": "opinion", "CHARACTER": "loose", "OTHER": "loose"}

AI_MIN_CONF = 75
AI_MAX_PER_RUN = 40
AI_TIME_BUDGET_S = 900        # at most 15 minutes of the shared job queue per run
SECOND_CHECK = True   # every proposed change is argued against once more before it reaches you
AI_LOGIC = 3          # bump when the evidence or checks change: every case is decided again
OWN = -1   # target meaning "a show of its own"
# The owner's reasons for the regrouping of December 27, 2026 (Macross, Saint Seiya, Getter Robo, Yamato, Evangelion, Ghost in the
# Shell, Dragon Ball, Naruto): the AI gets them with every case, whatever is written in the preferences box
WATCH_ORDER = ("an entry goes with the show whose story and cast it CONTINUES, not with a later series that shares the brand (Saint Seiya's Hades "
               "chapters continue the 1986 series, not Omega; The Last: Naruto the Movie ends Naruto Shippuden, so it is Naruto, while Boruto, "
               "with a new generation of leads, is its own show; Battle of Gods and Resurrection F are Dragon Ball Z films); a film goes with the "
               "series named in its title (the Frontier films with Macross Frontier, the Delta films with Macross Delta); a film series that "
               "retells the TV series is its own show (Evangelion 1.0-3.0+1.01), and so are a remake AND its sequels (Star Blazers 2199, 2202, "
               "2205, 3199); a film and its own sequel or new cut are one show (Ghost in the Shell 1995, 2.0, Innocence), but another continuity "
               "of the same title is not (Stand Alone Complex, Arise); 1970s originals never share a show with a later reimagining (Getter Robo "
               "and G / Armageddon / Arc)")
DEFAULT_PREFS = ("Group like Western TV: one show = one story with its leads, followed in order (all of Lupin's TV parts), with films, OVAs "
                 "and recaps as specials; a brand such as Macross or Gundam is several shows. Same-cast continuations "
                 "are the same show. Spin-off SERIES with a different main cast are their own show (Railgun vs Index, Pokemon Concierge), "
                 "but spin-off FILMS go in the main show. Remakes and alternate versions are their own show (Kanon 2002 vs 2006, FMA vs "
                 "Brotherhood) unless I mark a collection 'keep versions together' (Fate/stay night routes). Alternate universes, parodies "
                 "and crossovers are their own show. Big franchises stay split the way I named my collections (Gundam timelines, Fate "
                 "universes); a collection I named may be themed (e.g. 'Alternate Universes').")

_last = {"ran_at": None, "summary": None}


def last_result():
    return dict(_last)


def preferences():
    return (db.get_setting("group_preferences", "") or "").strip() or DEFAULT_PREFS


# ------------------------------------------------------------------------------------------- helpers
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


def _rel_kind(t, rules=None, a=None, b=None):
    """'strong': continuity your Shoko settings group by (prequel/sequel/full story/summary; side-story films/OVAs).
    'opinion': allowed but a matter of taste (remakes = alternative version, settings, characters, and side stories that
    are full TV/web series, i.e. possible spin-off shows). 'loose': a link your settings exclude."""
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
        side = b if r == "sidestory" else a
        if str(side.get("type") or "").lower() in _SERIES_TYPES:
            return "opinion"
    return "strong"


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
        c.execute("CREATE TABLE IF NOT EXISTS group_ai_show (group_id INTEGER PRIMARY KEY, ctx_hash TEXT NOT NULL, result_json TEXT NOT NULL, "
                  "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS group_settings (group_id INTEGER PRIMARY KEY, name TEXT, note TEXT DEFAULT '', locked INTEGER DEFAULT 0, "
                  "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        try:
            c.execute("ALTER TABLE group_settings ADD COLUMN versions INTEGER DEFAULT 0")   # 'keep versions together'
        except Exception:
            pass
        c.execute("CREATE TABLE IF NOT EXISTS series_pins (series_id INTEGER PRIMARY KEY, name TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS group_state (series_id INTEGER PRIMARY KEY, group_id INTEGER, group_name TEXT, series_name TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS group_app_moves (series_id INTEGER PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP)")
        for col in ("series_ids", "group_names"):   # what a decision was about, for picking relevant memories
            try:
                c.execute(f"ALTER TABLE group_feedback ADD COLUMN {col} TEXT DEFAULT ''")
            except Exception:
                pass


def _house_rules():
    _ensure_tables()
    with db.db_conn() as c:
        gs = {r["group_id"]: dict(r) for r in c.execute("SELECT group_id, name, note, locked, COALESCE(versions,0) AS versions FROM group_settings")}
        pins = {r["series_id"] for r in c.execute("SELECT series_id FROM series_pins")}
    return gs, pins


# ----------------------------------------------------------------------------------------------- load
class Library:
    """Everything one check needs: series, groups, AniDB types, relation edges (direct and bridged through
    entries you don't own), TVDB mapping, house rules, and lazily AniList links."""

    def __init__(self):
        self.rules = shoko_rules()
        self.stats = {}
        try:
            from .anidata import kometa_index
            self.kom = kometa_index()
        except Exception as ex:
            print(f"[WARN] Groups: anime-ids index unavailable ({str(ex)[:80]})")
            self.kom = {"by_aid": {}, "aid_by_anilist": {}}
        self.series = {}
        for s in shoko_list_all("/api/v3/Series"):
            ids = s.get("IDs") or {}
            if ids.get("ID"):
                aid = int(ids.get("AniDB") or 0)
                k = self.kom["by_aid"].get(aid) or {}
                self.series[int(ids["ID"])] = {"id": int(ids["ID"]), "aid": aid, "name": s.get("Name") or f"Series #{ids['ID']}",
                                               "group": int(ids.get("ParentGroup") or 0), "top": int(ids.get("TopLevelGroup") or 0),
                                               "tvdb": k.get("tvdb_id"), "tvdb_season": k.get("tvdb_season"), "anilist": k.get("anilist_id"),
                                               "tmdb_movie": k.get("tmdb_movie_id"),
                                               "eps": int(((s.get("Sizes") or {}).get("Total") or {}).get("Episodes") or 0),
                                               "files": sum(int(v or 0) for v in ((s.get("Sizes") or {}).get("Local") or {}).values())}
        self.groups = {}
        # includeEmpty: Shoko hides groups whose series have no files yet; they still exist and hold series
        for g in shoko_list_all("/api/v3/Group", "&topLevelOnly=false&includeEmpty=true"):
            self._add_group(g)
        missing = sorted({s["group"] for s in self.series.values()} - set(self.groups) - {0})
        for gid in missing[:300]:
            try:
                self._add_group(http_pool.shoko_req("GET", f"/api/v3/Group/{gid}", timeout=10) or {})
            except Exception:
                pass
        self.anime = {}
        try:
            for a in shoko_list_all("/api/v3/Series/AniDB", page_cap=250):
                if a.get("ShokoID"):
                    self.anime[int(a["ID"])] = {"type": str(a.get("Type") or ""), "air": _date(a.get("AirDate")), "title": a.get("Title")}
        except Exception as ex:
            print(f"[WARN] Groups: AniDB list unavailable ({str(ex)[:80]}); type-based checks limited")
        self.members = collections.defaultdict(set)
        for sid, s in self.series.items():
            self.members[s["group"]].add(sid)
        self.kids = collections.Counter(int(g["parent"]) for g in self.groups.values() if g.get("parent"))
        self.house, self.pins = _house_rules()
        self._load_relations()
        self.al_links = {}
        self.al_cat = {}

    def _add_group(self, g):
        ids = g.get("IDs") or {}
        if ids.get("ID"):
            self.groups[int(ids["ID"])] = {"id": int(ids["ID"]), "name": g.get("Name"), "custom": bool(g.get("HasCustomName")),
                                           "parent": ids.get("ParentGroup"), "preferred": ids.get("PreferredSeries"), "main": ids.get("MainSeries")}

    def extra(self, x):
        """A lone pilot or special (one episode, no film): it stays with the show it belongs to, whatever AniDB calls the link."""
        return 0 < self.series[x].get("eps", 0) <= 1 and self.typ(x) not in ("movie", "")

    def empty(self, xs):
        """You have no file of any of these: Shoko only lists them, and where they'd go changes nothing you see."""
        return all(self.series[x].get("files", 1) == 0 for x in xs)

    def _load_relations(self):
        by_aid = {s["aid"]: sid for sid, s in self.series.items() if s["aid"]}
        self.by_aid = by_aid
        aadj = collections.defaultdict(dict)       # aid -> {aid: (rel, kind)} over ALL AniDB entries Shoko knows
        n = 0

        def add(a1, a2, t):
            nonlocal n
            a1, a2 = int(a1 or 0), int(a2 or 0)
            if not a1 or not a2 or a1 == a2:
                return
            r = _norm_rel(t)
            k = _rel_kind(t, self.rules, self.anime.get(a1), self.anime.get(a2))
            for x, y, rr in ((a1, a2, r), (a2, a1, _REVERSE.get(r, r))):
                old = aadj[x].get(y)
                if not old or _RANK[k] > _RANK[old[1]]:
                    aadj[x][y] = (rr, k)
            n += 1
        try:
            for r in shoko_list_all("/api/v3/Series/AniDB/Relations"):
                add((r.get("IDs") or {}).get("AniDB"), (r.get("RelatedIDs") or {}).get("AniDB"), r.get("Type"))
            self.stats["relations"] = f"{n} AniDB relations (bulk)"
        except Exception as ex:
            failed = 0
            for sid in self.series:
                try:
                    for r in http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/AniDB/Relations", timeout=10) or []:
                        add((r.get("IDs") or {}).get("AniDB"), (r.get("RelatedIDs") or {}).get("AniDB"), r.get("Type"))
                except Exception:
                    failed += 1
            self.stats["relations"] = f"{n} AniDB relations (per series; bulk failed: {str(ex)[:60]}; {failed} series failed)"
        self.edges = collections.defaultdict(dict)   # sid -> {sid: kind}
        self.cat = collections.defaultdict(dict)     # sid -> {sid: link category, see _CAT_ORDER}
        self.rtypes = collections.defaultdict(dict)  # sid -> {sid: label}
        for a, nb in aadj.items():
            s1 = by_aid.get(a)
            if not s1:
                continue
            for b, (r, k) in nb.items():
                s2 = by_aid.get(b)
                if s2 and s2 != s1:
                    kw = self._western(s1, s2, k)
                    cat = "newshow" if (kw != k and _rel_cat(r, k) == "continuity") else self._refine(s1, s2, _rel_cat(r, k))
                    rr = _REVERSE.get(r, r)
                    self._edge(s1, s2, kw, LABELS.get(r, r), cat, LABELS.get(rr, rr))
        # Bridges: season 2 -> film you don't own -> season 3 is still one story. Walk through up to two
        # entries you don't own (continuity only for the second hop); the link is as weak as its weakest step.
        bridged = 0
        for a in list(aadj):
            s1 = by_aid.get(a)
            if not s1:
                continue
            frontier = [(u, k, r, [u]) for u, (r, k) in aadj[a].items() if u not in by_aid]
            for depth in (1, 2):
                nxt = []
                for u, k, r, path in frontier:
                    for b, (r2, k2) in aadj.get(u, {}).items():
                        kk = min(k, k2, key=lambda z: _RANK[z])
                        s2 = by_aid.get(b)
                        if s2 and s2 != s1:
                            kw = self._western(s1, s2, kk)
                            cat = self._refine(s1, s2, _worst(_rel_cat(r, k), _rel_cat(r2, k2), "newshow" if kw != kk else "continuity"))
                            via = f" via AniDB #{', #'.join(map(str, path))} (not in your library)"
                            lbl = f"{LABELS.get(r, r)} → {LABELS.get(r2, r2)}{via}"
                            rlbl = f"{LABELS.get(_REVERSE.get(r2, r2), r2)} → {LABELS.get(_REVERSE.get(r, r), r)}{via}"
                            bridged += self._edge(s1, s2, kw, lbl, cat, rlbl)
                        elif not s2 and b != a and b not in path and depth == 1 and kk == "strong":
                            nxt.append((b, kk, r, path + [b]))
                frontier = nxt
        self.stats["bridged"] = bridged

    def same_cast(self, a, b):
        """'Horimiya: The Missing Pieces' continues 'Horimiya': the title plus a subtitle after a colon (whatever TVDB
        says). Without a colon the shorter title needs two words and, for two TV series, the same TVDB show
        (so 'Pokemon Concierge' is not 'Pokemon')."""
        ra, rb = (re.sub(r"\s*\(\d{4}\)$", "", self.series[x]["name"]).strip().lower() for x in (a, b))
        rs, rl = sorted((ra, rb), key=len)
        if len(rs) >= 4 and rl.startswith(rs + ":"):
            return not self.al_spinoff(a, b)   # 'My Hero Academia: Vigilantes' is a spin-off, not a continuation
        ta, tb = _norm_title(self.series[a]["name"]), _norm_title(self.series[b]["name"])
        short, long_ = sorted((ta, tb), key=len)
        if len(short) < 4 or short == long_ or " " not in short or not long_.startswith(short + " "):
            return False
        sa, sb = self.series[a], self.series[b]
        if sa.get("tvdb") and sb.get("tvdb") and sa["tvdb"] != sb["tvdb"] and self.typ(a) in _SERIES_TYPES and self.typ(b) in _SERIES_TYPES:
            return False
        return True

    def al_spinoff(self, a, b):
        """Does AniList call one of the two a SPIN_OFF of the other? (cached AniList data; False when unknown)"""
        memo = self.__dict__.setdefault("_al_spin", {})
        k = (min(a, b), max(a, b))
        if k not in memo:
            memo[k] = False
            ia, ib = self.series[a].get("anilist"), self.series[b].get("anilist")
            if ia and ib:
                try:
                    from .anidata import anilist_fetch
                    data = anilist_fetch([ia, ib])
                    for x, other in ((ia, ib), (ib, ia)):
                        for e in (((data.get(x) or {}).get("relations") or {}).get("edges") or []):
                            if int((e.get("node") or {}).get("id") or 0) == other and e.get("relationType") == "SPIN_OFF":
                                memo[k] = True
                except Exception:
                    pass
        return memo[k]

    def shared_title(self, a, b, strict=False):
        """Do the two titles share a real word (Blood+ / Blood: The Last Vampire)? Works linked only by author or
        cameo (Your Name / The Garden of Words) don't. strict: every word of the shorter title is in the longer
        (Macross 7 / Macross Frontier yes; Fate/Apocrypha / Fate/stay night no: 'Fate' alone is the whole brand)."""
        wa = {w for w in _WORD.findall(_norm_title(self.series[a]["name"])) if w not in _STOP and len(w) >= 4 and not w.isdigit()}
        wb = {w for w in _WORD.findall(_norm_title(self.series[b]["name"])) if w not in _STOP and len(w) >= 4 and not w.isdigit()}
        if not (wa & wb):
            return False
        short, long_ = sorted((wa, wb), key=len)
        return not strict or short <= long_

    def titled_show(self, x, gids):
        """The one show among gids whose series is named in x's title: 'Macross Delta the Movie' is Delta's though it has as many
        links to Macross Frontier. The longest name wins; two equally long ones decide nothing. -> group id or None"""
        def words(sid):
            t = _norm_title(self.series[sid]["name"].replace("\u0394", "Delta").replace("\u03b4", "delta"))
            return {w for w in t.split() if w not in _STOP and w not in ("no", "to", "of", "a", "tv")}
        mine, best = words(x), {}
        for g in gids:
            for y in self.members.get(g, ()):
                w = words(y)
                if y != x and self.typ(y) in _SERIES_TYPES and w and w <= mine and any(len(z) >= 4 for z in w):
                    best[g] = max(best.get(g, 0), len(w))
        top = [g for g, n in best.items() if n == max(best.values())]
        return top[0] if len(top) == 1 else None

    def _refine(self, s1, s2, cat):
        """Same-cast continuations and films/specials of a franchise are part of a show, whatever AniDB calls the link
        (remakes excepted). AniDB 'same setting' only means one universe when the titles share a word."""
        filmish = self.typ(s1) in _FILMISH or self.typ(s2) in _FILMISH
        if cat == "crossover" and any(_VS.search(self.series[x]["name"]) for x in (s1, s2)):
            return cat   # 'LUPIN THE 3rd vs. CAT'S EYE' is a crossover, not a film of either show
        if cat in ("spinoff", "crossover", "universe") or (cat == "altuniverse" and filmish):
            if self.same_cast(s1, s2):
                return "samecast"
            if cat == "altuniverse":
                return cat
            if filmish and self.shared_title(s1, s2):
                return "film"
        if cat == "universe" and not self.shared_title(s1, s2, strict=True):
            return "setting"
        return cat

    def _western(self, s1, s2, k):
        """Two TV/web series that TVDB lists as DIFFERENT shows (Fate/Zero vs Fate/stay night, Boruto vs Naruto) are
        separate shows in Western terms even when AniDB calls one the prequel/sequel: leave that to review."""
        if k != "strong":
            return k
        a, b = self.series[s1], self.series[s2]
        if a.get("tvdb") and b.get("tvdb") and a["tvdb"] != b["tvdb"] and self.typ(s1) in _SERIES_TYPES and self.typ(s2) in _SERIES_TYPES:
            return "opinion"
        return k

    def _edge(self, s1, s2, k, label, cat="continuity", rlabel=None):
        """label: how s2 relates to s1 ('Sequel' = s2 is the sequel); rlabel: the same link seen from s2."""
        old = self.edges[s1].get(s2)
        if old and (_RANK[old] > _RANK[k] or (_RANK[old] == _RANK[k] and _CAT_ORDER[self.cat[s1][s2]] <= _CAT_ORDER[cat])):
            return 0
        self.edges[s1][s2] = self.edges[s2][s1] = k
        self.cat[s1][s2] = self.cat[s2][s1] = cat
        self.rtypes[s1][s2] = label
        self.rtypes[s2][s1] = rlabel or label
        return 1

    # ------------------------------------------------------------------ small accessors
    def air(self, sid):
        return (self.anime.get(self.series[sid]["aid"]) or {}).get("air") or datetime.date(9999, 1, 1)

    def typ(self, sid):
        return str((self.anime.get(self.series[sid]["aid"]) or {}).get("type") or "").lower()

    def gname(self, gid):
        return (self.groups.get(gid) or {}).get("name") or f"Group #{gid}"

    def named(self, gid):
        return bool((self.groups.get(gid) or {}).get("custom"))

    def locked(self, gid):
        return bool((self.house.get(gid) or {}).get("locked"))

    def versions(self, gid):
        return bool((self.house.get(gid) or {}).get("versions"))

    def link_verdict(self, x, y, gid=None, rules=None):
        """Owner's verdict on the link x-y, judged for collection gid (its 'keep versions together' flag)."""
        cat = self.cat.get(x, {}).get(y) or self.al_cat.get(x, {}).get(y)
        if cat is None:
            return None, None
        return verdict(cat, rules or hard_rules(), self.versions(gid) if gid else False), cat

    def note(self, gid):
        return ((self.house.get(gid) or {}).get("note") or "").strip()

    def lone(self, gid):
        g = self.groups.get(gid, {})
        return len(self.members.get(gid, ())) == 1 and not g.get("custom") and not self.kids.get(gid)

    def arr_titles(self):
        """Your Sonarr/Radarr libraries: how Western TV lists each show (TVDB id -> title) and film (TMDB id -> title)."""
        if not hasattr(self, "_arr"):
            self._arr = ({}, {})
            try:
                from . import clients
                if config.ANIME_SONARR_URL:
                    self._arr[0].update({int(x["tvdbId"]): x.get("title") for x in clients.sonarr_series_list() if x.get("tvdbId")})
                if config.ANIME_RADARR_URL:
                    self._arr[1].update({int(x["tmdbId"]): x.get("title") for x in clients.radarr_movie_list() if x.get("tmdbId")})
            except Exception as ex:
                print(f"[WARN] Groups: Sonarr/Radarr titles unavailable ({str(ex)[:80]})")
        return self._arr

    def western(self, sid):
        """'Sonarr: "A Certain Magical Index" season 2' - the Western listing, the best reference for show boundaries."""
        s = self.series[sid]
        son, rad = self.arr_titles()
        if s.get("tvdb"):
            seas = s.get("tvdb_season")
            where = "specials" if seas == 0 else (f"season {seas}" if seas is not None else "")
            t = son.get(int(s["tvdb"]))
            return (f'Sonarr: "{t}" {where}' if t else f"TVDB show #{s['tvdb']} {where}").strip()
        if s.get("tmdb_movie"):
            t = rad.get(int(s["tmdb_movie"]))
            return f'Radarr film: "{t}"' if t else f"TMDB film #{s['tmdb_movie']}"
        return ""

    def ent(self, sid):
        a = self.anime.get(self.series[sid]["aid"]) or {}
        s = self.series[sid]
        w = self.western(sid)
        return f"{s['name']} [{a.get('type') or '?'}, {a['air'].year if a.get('air') else '?'}{', ' + w if w else ''}]"

    # ------------------------------------------------------------------ evidence
    def anilist_links(self, sids):
        """AniList relations (and one hop through AniList entries you don't own) for the given series -> self.al_links."""
        todo = [x for x in sids if x not in self.al_links and self.series[x].get("anilist")]
        if not todo:
            return
        try:
            from .anidata import anilist_fetch
            al_to_sid = {s["anilist"]: sid for sid, s in self.series.items() if s.get("anilist")}
            first = anilist_fetch([self.series[x]["anilist"] for x in todo])
            pending, second = collections.defaultdict(list), set()
            for x in todo:
                self.al_links[x] = {}
                m = first.get(self.series[x]["anilist"]) or {}
                for e in ((m.get("relations") or {}).get("edges") or []):
                    nid, rt = int((e.get("node") or {}).get("id") or 0), e.get("relationType")
                    if (e.get("node") or {}).get("type") not in (None, "ANIME") or not nid:
                        continue
                    if nid in al_to_sid and al_to_sid[nid] != x:
                        y = al_to_sid[nid]
                        k, c = self._al_kind_cat(x, y, rt)
                        self.al_links[x][y] = (k, f"AniList {rt}")
                        self.al_cat.setdefault(x, {})[y] = c
                    elif _AL_KIND.get(rt) == "strong":
                        pending[x].append((nid, rt))
                        second.add(nid)
            nodes = anilist_fetch(sorted(second)[:400]) if second else {}
            for x, lst in pending.items():
                for nid, rt in lst:
                    for e in (((nodes.get(nid) or {}).get("relations") or {}).get("edges") or []):
                        y = al_to_sid.get(int((e.get("node") or {}).get("id") or 0))
                        rt2 = e.get("relationType")
                        if y and y != x and y not in self.al_links[x]:
                            k2, c2 = self._al_kind_cat(x, y, rt2)
                            self.al_links[x][y] = (k2, f"AniList {rt} → {rt2} via AniList #{nid} (not in your library)")
                            self.al_cat.setdefault(x, {})[y] = _worst(_AL_CAT.get(rt, "continuity"), c2)
        except Exception as ex:
            print(f"[WARN] Groups: AniList links unavailable ({str(ex)[:80]})")

    def _al_kind_cat(self, x, y, rt):
        """AniList relation -> (kind, category) with the same Western checks as AniDB links: a SIDE_STORY/PARENT that is
        a full TV/web series is a possible spin-off show, and TV/web continuity across different TVDB shows is a new show."""
        k, c = _AL_KIND.get(rt, "loose"), _AL_CAT.get(rt, "continuity")
        if rt in ("SIDE_STORY", "PARENT"):
            side = y if rt == "SIDE_STORY" else x
            if self.typ(side) in _SERIES_TYPES:
                return "opinion", self._refine(x, y, "spinoff")
        if k == "strong" and self._western(x, y, k) != k:
            return "opinion", "newshow"
        return k, self._refine(x, y, c)

    def ties(self, x, others):
        """Evidence that x belongs with any of `others` -> list of (strength, text, category).
        strength: strong|opinion|loose; category: continuity|newshow|spinoff|remake|crossover|tvdb|title."""
        out = []
        s = self.series[x]
        for y in others:
            if y == x:
                continue
            k = self.edges.get(x, {}).get(y)
            if k:
                out.append((k, f"AniDB {self.rtypes.get(x, {}).get(y, 'related')}: {self.series[y]['name']}", self.cat.get(x, {}).get(y, "continuity")))
            al = self.al_links.get(x, {}).get(y)
            if al:
                out.append((al[0], f"{al[1]}: {self.series[y]['name']}", self.al_cat.get(x, {}).get(y, "continuity")))
            if s.get("tvdb") and s["tvdb"] == self.series[y].get("tvdb"):
                out.append(("strong", f"same TVDB show (#{s['tvdb']}) as {self.series[y]['name']}", "tvdb"))
            if _titles_similar(s["name"], self.series[y]["name"]):
                out.append(("loose", f"similar title to {self.series[y]['name']}", "title"))
        return out

    def ties_to_group(self, x, gid):
        return self.ties(x, [y for y in self.members.get(gid, ()) if y != x])

    def real_ties_to_group(self, x, gid):
        """Relations or a shared TVDB show; a similar title alone doesn't count ('Gundam' is in every Gundam title)."""
        return [t for t in self.ties_to_group(x, gid) if t[2] != "title"]


# -------------------------------------------------------------------------------------------- analyse
def analyse(lib):
    """Rule-based suggestions -> [(kind, sid, target_gid, safe, reason, evidence)]."""
    S, fixes = lib.series, []
    blocked = lambda x, *gids: x in lib.pins or any(lib.locked(g) for g in gids if g)

    # Franchise components over continuity links
    seen = set()
    for start in S:
        if start in seen:
            continue
        comp, stack = [], [start]
        seen.add(start)
        while stack:
            x = stack.pop()
            comp.append(x)
            for y, k in lib.edges.get(x, {}).items():
                if k == "strong" and y not in seen:
                    seen.add(y)
                    stack.append(y)
        if len(comp) < 2:
            continue
        orphans = [x for x in comp if lib.lone(S[x]["group"])]
        if not orphans:
            continue
        settled = collections.Counter(S[x]["group"] for x in comp if not lib.lone(S[x]["group"]))
        if not settled:
            first = min(comp, key=lambda x: (lib.air(x), x))
            tgt = S[first]["group"]
            for x in sorted(comp, key=lib.air):
                if x != first and not blocked(x, S[x]["group"], tgt):
                    ev = [t for t in lib.ties(x, comp) if t[0] == "strong"][:4]
                    fixes.append(("gather", x, tgt, True, f"Same continuity as '{S[first]['name']}'; all {len(comp)} entries sit in separate "
                                  f"groups, so gather them under the earliest one", ev))
            continue
        for x in orphans:
            nb = collections.Counter(S[y]["group"] for y, k in lib.edges.get(x, {}).items() if k == "strong" and not lib.lone(S[y]["group"]))
            if not nb:
                nb = settled
            tops = {S[next(y for y in comp if S[y]['group'] == g)]["top"] for g in nb}
            own = lib.titled_show(x, nb)
            tgt = own or nb.most_common(1)[0][0]
            if blocked(x, S[x]["group"], tgt):
                continue
            ev = [t for t in lib.ties_to_group(x, tgt) if t[0] == "strong"][:4]
            if len(nb) == 1 or len(tops) == 1 or own:
                fixes.append(("move", x, tgt, True, f"Alone in its own group, but its continuity relatives are all in '{lib.gname(tgt)}'" if not own or len(nb) == 1
                              else f"Alone in its own group; its title names '{lib.gname(tgt)}', which it is tied to by continuity", ev))
            else:
                opts = ", ".join(f"'{lib.gname(g)}'" for g, _ in nb.most_common(4))
                fixes.append(("ambiguous", x, tgt, False, f"Related by continuity to several collections ({opts}); suggested '{lib.gname(tgt)}' (most relatives)", ev))

    # Misplaced / stray: judged on ALL evidence (relations incl. bridges and loose ones, AniList, TVDB, title)
    flagged = []
    for gid, mem in lib.members.items():
        if len(mem) < 2 or lib.locked(gid):
            continue
        for x in mem:
            if x in lib.pins:
                continue
            if not lib.ties_to_group(x, gid):
                flagged.append(x)
    lib.anilist_links(flagged)   # second source before calling anything a stray
    for x in flagged:
        gid = S[x]["group"]
        inside = lib.ties_to_group(x, gid)
        if inside:
            continue
        outside = collections.Counter(S[y]["group"] for y, k in lib.edges.get(x, {}).items() if k == "strong" and S[y]["group"] != gid)
        for y, (k, _t) in lib.al_links.get(x, {}).items():
            if k == "strong" and S[y]["group"] != gid:
                outside[S[y]["group"]] += 1
        if outside:
            tgt = outside.most_common(1)[0][0]
            if not lib.locked(tgt):
                fixes.append(("misplaced", x, tgt, False, f"Nothing ties it to '{lib.gname(gid)}' (no relation, TVDB show or similar title), but its "
                              f"continuity relatives are in '{lib.gname(tgt)}'" + (f" (and {len(outside) - 1} other group(s))" if len(outside) > 1 else ""),
                              [t for t in lib.ties_to_group(x, tgt) if t[0] == "strong"][:4]))
        elif not lib.named(gid):
            # a collection you named may be themed on purpose: strays are only flagged in automatic groups. With nothing
            # at all linking it (relation, AniList, TVDB show, title) it is its own show: no AI needed (Rose of Versailles
            # inside a Nodame Cantabile group). When nothing in the group links to anything, the main entry keeps the group.
            g = lib.groups.get(gid) or {}
            main_sid = int(g.get("preferred") or g.get("main") or 0)
            if x == main_sid and all(not lib.ties_to_group(y, gid) for y in lib.members[gid]):
                continue
            fixes.append(("stray", x, OWN, False, f"Nothing ties it to the rest of '{lib.gname(gid)}': no AniDB/AniList relation, shared TVDB show "
                          f"or similar title, so it is its own show", []))

    # Main series: a film/special/music video represents the show while a main entry of the SAME story exists
    for gid, mem in lib.members.items():
        g = lib.groups.get(gid) or {}
        if len(mem) < 2 or g.get("preferred") or not lib.anime or lib.locked(gid):
            continue
        cur = int(g.get("main") or 0)
        # you accepted TV series over OVAs (R.O.D, Munto, Tamayura...): anything but a TV/web series may be replaced,
        # but only by a TV/web entry of the SAME story (never by a remake: El-Hazard's OVA keeps its show)
        if not cur or cur not in S or lib.typ(cur) in _SERIES_TYPES:
            continue
        # same story only: reachable from the current main over continuity links inside the group
        story, stack = {cur}, [cur]
        while stack:
            y = stack.pop()
            for z, k in lib.edges.get(y, {}).items():
                if k == "strong" and lib.cat.get(y, {}).get(z) in ("continuity", "samecast") and z in mem and z not in story:
                    story.add(z)
                    stack.append(z)
        worthy = [x for x in story if lib.typ(x) in _SERIES_TYPES and not lib.empty([x])]
        if not worthy:
            continue
        best = min(worthy, key=lambda x: (0 if S[x].get("tvdb_season") == 1 else 1, lib.air(x), x))
        why = "TVDB season 1" if S[best].get("tvdb_season") == 1 else "first main entry of the same story"
        effect = "poster and description" + ("" if lib.named(gid) else " (and its automatic name)")
        fixes.append(("main", best, gid, False, f"'{lib.gname(gid)}' is represented by '{S[cur]['name']}' ({lib.typ(cur) or 'unknown type'}); "
                      f"'{S[best]['name']}' is the {why}. Cosmetic: changes the show's {effect} in Jellyfin; watch order is unaffected", []))
    return [f for f in fixes if f[3] or f[0] == "main" or not lib.empty([f[1]])]


# ------------------------------------------------------------------------------------------- AI review
def _ai_candidates(lib, fixes):
    """Taste cases -> {sid: (kind, [candidate group ids], why, split)}; split = False or the series ids that would
    leave together as their own show."""
    S, out = lib.series, {}
    rules = hard_rules()
    lib.rule_rows, lib.settled = [], 0
    handled = {f[1] for f in fixes if f[0] in ("gather", "move")}
    skip = lambda x: x in lib.pins or lib.locked(S[x]["group"])

    def rels(x, ys):
        return ", ".join(sorted({lib.rtypes.get(x, {}).get(y, "related") for y in ys}))[:200]
    for kind, sid, tgt, safe, reason, ev in fixes:
        if kind in ("ambiguous", "misplaced") and not skip(sid):
            cands = {S[y]["group"] for y in lib.edges.get(sid, {})} | {S[y]["group"] for y in lib.al_links.get(sid, {})} | ({tgt} if tgt else set())
            out[sid] = (kind, cands, reason, [sid] if kind == "misplaced" else False)
    def why_txt(cats):
        return "; ".join(_CAT_TXT[c] for c in sorted(cats) if c in _CAT_TXT)

    # Lone series tied to other shows only by non-continuity links: your rules decide where they can
    for sid, s in S.items():
        if sid in out or sid in handled or skip(sid) or not lib.lone(s["group"]) or lib.empty([sid]):
            continue
        e = lib.edges.get(sid, {})
        if any(k == "strong" for k in e.values()):
            continue   # continuity: the safe move/gather rules handle it
        soft = [y for y in e if S[y]["group"] != s["group"] and not lib.locked(S[y]["group"])]
        if not soft:
            continue
        if all(lib.lone(S[y]["group"]) for y in soft) and all(lib.air(sid) < lib.air(y) for y in soft):
            continue   # two lone halves of a pair: decide once, from the later one
        verdicts = {y: lib.link_verdict(sid, y, S[y]["group"], rules) for y in soft}
        together = collections.Counter(S[y]["group"] for y, (v, c) in verdicts.items() if v == "together")
        if together:
            tgt = lib.titled_show(sid, together) or together.most_common(1)[0][0]
            if any(r[0] == "join" and r[2] == s["group"] and S[r[1]]["group"] == tgt for r in lib.rule_rows):
                continue   # the other half is already suggested to join this one
            cats = {verdicts[y][1] for y in soft if S[y]["group"] == tgt and verdicts[y][0] == "together"}
            lib.rule_rows.append(("join", sid, tgt, None, f"Alone, but linked to '{lib.gname(tgt)}' as {', '.join(sorted(cats))}. "
                                  f"Your rule: {why_txt(cats)}"))
            continue
        if all(v == "separate" for v, c in verdicts.values()):
            lib.settled += 1   # only links your rules keep separate: nothing to ask
            continue
        out[sid] = ("loose", {S[y]["group"] for y in soft}, f"A show of its own; related to other shows only by {rels(sid, soft)} "
                    f"(a matter of taste, not continuity)", False)

    # Auto groups holding more than one show (strands joined only by links your rules keep apart, or taste links)
    for gid, mem in lib.members.items():
        if len(mem) < 2 or lib.named(gid) or lib.locked(gid):
            continue

        def joined(y, z):
            if S[y].get("tvdb") and S[y]["tvdb"] == S[z].get("tvdb"):
                return True   # one TVDB show: seasons of one Western show
            v = lib.link_verdict(y, z, gid, rules)[0]
            return v == "together"
        comps, seen = [], set()
        for x in sorted(mem, key=lambda y: (lib.air(y), y)):
            if x in seen:
                continue
            comp, stack = [], [x]
            seen.add(x)
            while stack:
                y = stack.pop()
                comp.append(y)
                for z in list(lib.edges.get(y, {})) + [w for w in mem if w != y and S[w].get("tvdb") and S[w]["tvdb"] == S[y].get("tvdb")]:
                    if z in mem and z not in seen and joined(y, z):
                        seen.add(z)
                        stack.append(z)
            comps.append(sorted(comp, key=lambda y: (lib.air(y), y)))
        if len(comps) < 2:
            continue
        g = lib.groups.get(gid) or {}
        main_sid = int(g.get("preferred") or g.get("main") or 0)
        core = next((c for c in comps if main_sid in c), None) or max(comps, key=lambda c: (len(c), -lib.air(c[0]).toordinal()))
        for comp in comps:
            first = comp[0]
            if comp is core or first in out or first in handled or any(x in lib.pins for x in comp):
                continue
            if lib.empty(comp) or (len(comp) == 1 and lib.extra(first)):
                lib.settled += 1
                continue
            links = [(x, y) for x in comp for y in lib.edges.get(x, {}) if y in mem and y not in comp]
            if not links:
                continue
            elsewhere = {S[y]["group"] for x in comp for y in lib.edges.get(x, {}) if y not in mem}
            strand = f" together with its own {len(comp) - 1} follow-up(s)" if len(comp) > 1 else ""
            vs = [lib.link_verdict(x, y, gid, rules) for x, y in links]
            cats = {c for v, c in vs}
            if all(v == "separate" for v, c in vs) and cats != {"crossover"}:
                # your rules decide: this strand is its own show (review, no AI needed). A bare 'other'/'character'
                # link is too vague to split on (SSSS.Dynazenon, Galaxy Express 999): those go to the AI.
                lib.rule_rows.append(("split", first, OWN, comp, f"Inside '{lib.gname(gid)}' but linked to {S[core[0]]['name']} only as "
                                      f"{', '.join(sorted(cats))}{strand}. Your rule: {why_txt(cats)}"
                                      + (" (mark the collection 'keep versions together' if these versions belong in one show)" if "remake" in cats else "")))
                continue
            out[first] = ("split", elsewhere, f"Shares '{lib.gname(gid)}' with {S[core[0]]['name']} only through "
                          f"{rels(first, [y for x, y in links if x == first]) or 'a related entry'}{strand}"
                          + (" (a sequel TVDB lists as its own show: one show or two?)" if "newshow" in cats else " (one show or two?)"), comp)

    # One show per universe (and same-cast continuations): automatic groups that belong together are merged
    merged = set()
    for gid, mem in sorted(lib.members.items(), key=lambda t: len(t[1])):
        if len(mem) < 2 or gid in merged or lib.named(gid) or lib.locked(gid) or any(x in lib.pins for x in mem):
            continue
        targets = collections.Counter()
        cats_by = collections.defaultdict(set)
        for x in mem:
            for y, k in lib.edges.get(x, {}).items():
                g2 = S[y]["group"]
                if g2 == gid or g2 in merged or lib.locked(g2) or k == "strong":
                    continue
                v, c = lib.link_verdict(x, y, g2, rules)
                if v == "together" and c != "film":   # one shared film doesn't make two shows one
                    targets[g2] += 1
                    cats_by[g2].add(c)
        if not targets:
            continue
        tgt = targets.most_common(1)[0][0]
        tmem = lib.members.get(tgt, ())
        first_air = lambda ms: min(lib.air(y) for y in ms)
        if not lib.named(tgt) and (len(tmem) < len(mem) or (len(tmem) == len(mem) and first_air(tmem) > first_air(mem))):
            continue   # the bigger (or, at equal size, the older) show takes in the other; suggested from the other side
        first = min(mem, key=lambda y: (lib.air(y), y))
        if first in out or first in handled:
            continue
        cl = sorted(mem, key=lambda y: (lib.air(y), y))
        merged.add(gid)
        lib.rule_rows.append(("merge", first, tgt, cl, f"'{lib.gname(gid)}' ({len(mem)} entries) is linked to '{lib.gname(tgt)}' as "
                              f"{', '.join(sorted(cats_by[tgt]))}. Your rule: {why_txt(cats_by[tgt])}"))
    # TVDB: same show split over groups / several shows in one auto group
    by_tvdb = collections.defaultdict(set)
    for sid, s in S.items():
        if s.get("tvdb"):
            by_tvdb[s["tvdb"]].add(sid)
    for tv, sids in by_tvdb.items():
        if len({S[x]["group"] for x in sids}) < 2:
            continue
        first = min(sids, key=lambda y: (lib.air(y), y))
        for x in sids:
            if x == first or x in out or x in handled or skip(x) or not lib.lone(S[x]["group"]):
                continue
            others = {S[y]["group"] for y in sids if S[y]["group"] != S[x]["group"] and not lib.locked(S[y]["group"])}
            cats = {lib.cat.get(x, {}).get(y) for y in sids if y in lib.edges.get(x, {})} - {None}
            if len(others) == 1 and not (cats & {"remake", "crossover"}):
                tgt = next(iter(others))
                if any(r[0] == "join" and r[1] == x and r[2] == tgt for r in lib.rule_rows):
                    continue   # already proposed as a join to the same show: one card, not two
                son = lib.arr_titles()[0].get(int(tv))
                show = f'"{son}"' if son else f"TVDB #{tv}"
                lib.rule_rows.append(("tvdb_move", x, tgt, None, f"Sonarr/TVDB lists it as part of the same show ({show}) as everything in "
                                      f"'{lib.gname(tgt)}'"))
                continue
            if others:
                out[x] = ("tvdb", others, f"Sonarr/TVDB lists it as part of the same show (TVDB #{tv}) as entries in another collection", False)
    for gid, mem in lib.members.items():
        if len(mem) < 2 or lib.named(gid) or lib.locked(gid):
            continue
        mem = {x for x in mem if x not in out and x not in lib.pins}
        shows = collections.defaultdict(list)
        for x in sorted(mem, key=lambda y: (lib.air(y), y)):
            if S[x].get("tvdb"):
                shows[S[x]["tvdb"]].append(x)
        series_shows = {tv for tv, xs in shows.items() if any(lib.typ(x) in _SERIES_TYPES for x in xs)}
        if len(series_shows) < 2:
            continue
        g = lib.groups.get(gid) or {}
        main_sid = int(g.get("preferred") or g.get("main") or 0)
        core = S.get(main_sid, {}).get("tvdb") if S.get(main_sid, {}).get("tvdb") in series_shows else min(series_shows, key=lambda tv: (lib.air(shows[tv][0]), tv))
        for tv in series_shows - {core}:
            cl = shows[tv]
            if cl[0] in out or cl[0] in handled:
                continue
            elsewhere = {S[y]["group"] for x in cl for y in lib.edges.get(x, {}) if y not in mem}
            out[cl[0]] = ("tvdb_split", elsewhere, f"'{lib.gname(gid)}' holds {len(series_shows)} different TVDB shows; this one (TVDB #{tv}"
                          + (f", with {', '.join(S[x]['name'] for x in cl[1:3])}" if len(cl) > 1 else "")
                          + f") is listed separately from {S[shows[core][0]]['name']} (TVDB #{core}): spin-off, new-lead sequel, remake or mismatch?", cl)
    res = {}
    for sid, (k, c, why, split) in out.items():
        c = sorted(g for g in c - {S[sid]["group"], 0} if not lib.locked(g))
        if lib.empty(split or [sid]) or (k in ("split", "tvdb_split") and len(split or ()) == 1 and lib.extra(sid)):
            continue
        if c or split:
            res[sid] = (k, c, why, split)
    lib.rule_rows = [r for r in lib.rule_rows if not lib.empty(r[3] or [r[1]])]
    return res


def _ctx_hash(*parts):
    model = config.REASON_MODEL if big_model_wanted() else config.OLLAMA_MODEL   # a new model re-decides every case
    return hashlib.sha1(json.dumps([preferences(), model, AI_LOGIC, *parts], default=str).encode()).hexdigest()[:16]


def _case_hash(lib, sid, cands):
    gids = [lib.series[sid]["group"], *cands]
    return _ctx_hash(sid, gids, [lib.note(g) for g in gids])


_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = {"the", "and", "season", "movie", "series", "show", "part", "final", "new", "special", "into", "from", "with", "its", "own"}


def _feedback_examples(limit=20, about=None):
    """Your past decisions for the model: the ones about the same series / collections / franchise words first,
    then the most recent. `about` = (series ids, group names, title text)."""
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT id, decision, note, COALESCE(series_ids,'') AS sids, COALESCE(group_names,'') AS gnames "
                                           "FROM group_feedback ORDER BY id DESC LIMIT 2000")]
    if not about:
        return [f"{r['decision']}: {r['note']}" for r in rows[:limit]]
    sids, gnames, text = about
    words = {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}

    def score(r):
        sc = 0
        sc += 10 * sum(1 for x in sids if f",{x}," in r["sids"])
        sc += 5 * sum(1 for g in gnames if g and f"|{g}|" in r["gnames"])
        sc += len(words & {w for w in _WORD.findall(r["note"].lower()) if w not in _STOP})
        return sc
    # only decisions about the same series, collections or franchise words: an unrelated ruling (a spin-off rejected
    # elsewhere) must not decide this case (it kept The Rose of Versailles inside Nodame Cantabile)
    relevant = [r for r in sorted(rows, key=lambda r: (-score(r), -r["id"])) if score(r) >= 2][:limit]
    return [f"{r['decision']}: {r['note']}" for r in relevant]


def _record_feedback(detail, decision, kind="", reason=""):
    """Remember what you did with a suggestion so later AI reviews follow your taste."""
    d = detail or {}
    if kind == "main" or str(kind).endswith("main"):
        note = f"making '{d.get('series')}' represent '{d.get('to_name')}'"
    else:
        tgt = "its own show" if d.get("own") else f"'{d.get('to_name')}'"
        note = f"moving '{d.get('series')}' from '{d.get('from_name')}' into {tgt}"
    if reason:
        note += f" (reason: {reason})"
    ids = {d.get("series_id")} | set(d.get("cluster_ids") or [])
    names = {d.get("from_name"), d.get("to_name")} - {None, "its own show"}
    with db.db_conn() as c:
        c.execute("INSERT INTO group_feedback (decision, note, series_ids, group_names) VALUES (?, ?, ?, ?)",
                  (decision, note[:400], "," + ",".join(str(x) for x in ids if x) + ",", "|" + "|".join(sorted(n for n in names if n)) + "|"))


def _anilist_blurb(lib, sid):
    try:
        from .anidata import anilist_fetch, anilist_title
        al = lib.series[sid].get("anilist")
        if al:
            m = anilist_fetch([al]).get(al) or {}
            from .anidata import anilist_related
            return {"title": anilist_title(m), "format": m.get("format"), "genres": m.get("genres"), "mal_id": m.get("idMal"),
                    "about": re.sub(r"<[^>]+>|\s+", " ", m.get("description") or "")[:420],
                    "anilist_relations_all": anilist_related(m)}
    except Exception:
        pass
    return None


_TRUSTED = ("wikipedia.org", "animenewsnetwork.com", "anidb.net", "anilist.co", "myanimelist.net", "livechart.me",
            "thetvdb.com", "fandom.com", "crunchyroll.com", "themoviedb.org", "anime-planet.com", "kitsu.app", "chiaki.site")
_TRUSTED_PATHS = ("reddit.com/r/anime/wiki",)   # r/anime's human-curated watch order guides (not the rest of Reddit)
WEB_CACHE_DAYS = 30
_UA = {"User-Agent": "shoko-ai-matcher (https://github.com/Dumbkid234/shoko-ai-matcher; self-hosted anime library tool)"}


def _cached(key, fn, days=WEB_CACHE_DAYS):
    """Small 30-day cache (web_cache table) shared by all outside sources. Failures are cached for a day."""
    now = int(time.time())
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
        r = c.execute("SELECT results_json, at FROM web_cache WHERE q=?", (key,)).fetchone()
    if r:
        val = json.loads(r["results_json"])
        failed = isinstance(val, dict) and val.get("_failed")
        if now - r["at"] < (86400 if failed else days * 86400):
            return None if failed else val
    try:
        val = fn()
    except Exception as e:
        config.diag_log("GROUPS", f"source unavailable ({key.split(':')[0]}): {str(e)[:120]}")
        val = {"_failed": True}
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO web_cache (q, results_json, at) VALUES (?, ?, ?)", (key, json.dumps(val), now))
    return None if isinstance(val, dict) and val.get("_failed") else val


def _get_json(url, timeout=15):
    raw = http_pool.http_bytes("GET", url, headers=dict(_UA, Accept="application/json"), timeout=timeout)   # raises on 4xx/5xx
    return json.loads(raw.decode("utf-8", "replace"))


def wikipedia_intro(title):
    """Opening paragraphs of the best-matching English Wikipedia article for an anime. Wikipedia's lead usually
    says outright whether something is a sequel, spin-off, remake or set in the same universe. No SearXNG needed."""
    def run():
        qs = urllib.parse.urlencode({"action": "query", "format": "json", "redirects": 1, "generator": "search",
                                     "gsrsearch": f"{title} anime", "gsrlimit": 3, "prop": "extracts", "exintro": 1,
                                     "explaintext": 1, "exchars": 900})
        pages = (_get_json(f"https://en.wikipedia.org/w/api.php?{qs}").get("query") or {}).get("pages") or {}
        words = {w for w in _WORD.findall(title.lower()) if w not in _STOP and len(w) > 2}
        best = []
        for p in sorted(pages.values(), key=lambda p: p.get("index", 99)):
            t, ext = p.get("title") or "", re.sub(r"\s+", " ", p.get("extract") or "").strip()
            if ext and words & set(_WORD.findall(t.lower())):
                best.append(f"Wikipedia '{t}': {ext[:700]}")
        return best[:2]
    return _cached(f"wiki:{title.lower()}", run)


def _ranime_sections():
    """r/anime's watch order wiki, split into franchise sections (fetched once, cached 30 days)."""
    def run():
        md = ""
        for host in ("https://old.reddit.com", "https://www.reddit.com"):
            try:
                md = ((_get_json(f"{host}/r/anime/wiki/watch_order.json").get("data") or {}).get("content_md") or "")
                if md:
                    break
            except Exception:
                continue
        if not md:
            raise RuntimeError("r/anime wiki not reachable (Reddit may block this server)")
        secs, cur, buf = {}, None, []
        for line in md.splitlines():
            m = re.match(r"\s*(?:#{1,4}\s*|\*\*)(.+?)(?:\*\*)?\s*$", line)
            if m and len(m.group(1)) < 90 and not line.strip().startswith(("* ", "- ")):
                if cur and buf:
                    secs[cur] = "\n".join(buf)[:1500]
                cur, buf = m.group(1).strip(" #*"), []
            elif cur and line.strip():
                buf.append(line.strip())
        if cur and buf:
            secs[cur] = "\n".join(buf)[:1500]
        return secs
    return _cached("ranime:watch_order", run) or {}


def ranime_watch_order(*names):
    """The r/anime watch order section for a franchise, if the wiki has one."""
    secs = _ranime_sections()
    if not secs:
        return None
    for n in names:
        nt = _norm_title(n)
        if len(nt) < 3:
            continue
        for head, body in secs.items():
            h = _norm_title(head)
            if h and (nt.startswith(h) or h.startswith(nt)) and len(h) >= 3:
                return f"r/anime watch order '{head}': {body[:900]}"
    return None


_PLOT_HEADS = ("plot", "synopsis", "premise", "story", "overview", "summary")


def wikipedia_plot(title):
    """The plot/premise section of the best-matching English Wikipedia article: what actually happens and to whom,
    which says more about continuity than the lead's marketing words ('reboot', 'remake')."""
    def run():
        qs = urllib.parse.urlencode({"action": "query", "format": "json", "redirects": 1, "generator": "search",
                                     "gsrsearch": f"{title} anime", "gsrlimit": 1, "prop": "extracts",
                                     "explaintext": 1, "exsectionformat": "wiki"})
        pages = (_get_json(f"https://en.wikipedia.org/w/api.php?{qs}").get("query") or {}).get("pages") or {}
        words = {w for w in _WORD.findall(title.lower()) if w not in _STOP and len(w) > 2}
        for p in pages.values():
            t, txt = p.get("title") or "", p.get("extract") or ""
            if not txt or not words & set(_WORD.findall(t.lower())):
                continue
            for m in re.finditer(r"^==+\s*([^=]+?)\s*==+\s*$", txt, re.M):
                if m.group(1).strip().lower().split()[0] in _PLOT_HEADS:
                    body = txt[m.end():]
                    nxt = re.search(r"^==\s*[^=]", body, re.M)
                    body = re.sub(r"\s+", " ", re.sub(r"^==+.*?==+\s*$", " ", body[:nxt.start()] if nxt else body, flags=re.M)).strip()
                    if body:
                        return f"Wikipedia '{t}' ({m.group(1).strip()}): {body[:800]}"
        return ""
    return _cached(f"wikiplot:{title.lower()}", run) or None


_jikan = {"down_until": 0}


def mal_relations(mal_id):
    """MyAnimeList's related entries (via the free Jikan API): a second, independently curated relation list.
    When Jikan doesn't answer, it is skipped for an hour instead of slowing every case."""
    if not mal_id:
        return None
    if time.time() < _jikan["down_until"]:
        return _manami_related(mal_id)

    def run():
        try:
            data = _get_json(f"https://api.jikan.moe/v4/anime/{int(mal_id)}/relations", timeout=8).get("data") or []
        except Exception:
            _jikan["down_until"] = time.time() + 3600
            raise
        out = []
        for r in data:
            names = [e.get("name") for e in (r.get("entry") or []) if e.get("type") == "anime" and e.get("name")]
            if names:
                out.append(f"{r.get('relation')}: {', '.join(names[:4])}")
        time.sleep(0.5)   # Jikan allows ~3 requests/second
        return out[:12]
    return _cached(f"jikan:{int(mal_id)}", run) or _manami_related(mal_id)


def _manami_related(mal_id):
    """Jikan unavailable (it stopped answering in late 2026): the offline anime database's related entries instead.
    They carry no relation type, so they are labelled as such."""
    try:
        from . import animedb
        rel = animedb.related_titles(mal_id=int(mal_id))
    except Exception:
        rel = []
    return [f"related (anime-offline-database, type not given): {', '.join(rel[:8])}"] if rel else None


_AL_CAST_Q = "query ($id: Int) { Media(id: $id, type: ANIME) { characters(role: MAIN, perPage: 25) { nodes { name { full } } } } }"


def main_cast(sid, lib=None):
    """Main characters of a series: AniDB's list via Shoko, else AniList's. Names only. Cached 14 days."""
    def run():
        rows = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}/Cast", timeout=20) or []
        out = []
        for r in rows:
            ch = r.get("Character") or {}
            if r.get("RoleDetails") == "Main Character" and ch.get("Name") and ch["Name"] not in out:
                out.append(ch["Name"])
        if not out and lib is not None and lib.series.get(sid, {}).get("anilist"):
            res = http_pool.http_json("POST", "https://graphql.anilist.co", payload={
                "query": _AL_CAST_Q, "variables": {"id": int(lib.series[sid]["anilist"])}}, timeout=20) or {}
            nodes = ((((res.get("data") or {}).get("Media") or {}).get("characters") or {}).get("nodes")) or []
            out = [(n.get("name") or {}).get("full") for n in nodes if (n.get("name") or {}).get("full")]
            time.sleep(2.1)   # AniList rate limit
        return out
    return _cached(f"cast:{int(sid)}", run, days=14) or []


def _name_key(n):
    t = "".join(c for c in unicodedata.normalize("NFKD", (n or "").lower()) if not unicodedata.combining(c))
    t = t.replace("ou", "o").replace("uu", "u").replace("oo", "o")   # Ryuuguu / Ryūgū / Ryugu
    return frozenset(w for w in re.findall(r"[a-z0-9]+", t) if len(w) > 1)


def cast_overlap(xs, ys, lib=None):
    """How many of the main characters of the series `xs` are also main characters in `ys`:
    (shared names, size of xs's main cast). Names are compared word by word, in any order (AniDB writes
    'Maebara Keiichi', AniList 'Keiichi Maebara'). Same cast = same show under the owner's rules."""
    a = {}
    for x in xs:
        for n in main_cast(x, lib):
            a.setdefault(_name_key(n), n)
    b = {_name_key(n) for y in ys for n in main_cast(y, lib)}
    a.pop(frozenset(), None)
    return [a[k] for k in a if k in b], len(a)


def _overlap_txt(shared, n, name):
    if not n:
        return None
    return f"{len(shared)} of {n} main characters also lead '{name}'" + (f" ({', '.join(shared[:6])})" if shared else "")


def sources_status():
    """For the Debug Report: what the AI's outside sources have returned lately (counts only, no content)."""
    out = {"searxng": bool(config.SEARXNG_URL)}
    try:
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
            for name, pat in (("wikipedia", "wiki:%"), ("wikipedia_plot", "wikiplot:%"), ("myanimelist_jikan", "jikan:%"),
                              ("anidb_cast", "cast:%"), ("ranime_wiki", "ranime:%"), ("web_search", "%")):
                rows = c.execute("SELECT results_json FROM web_cache WHERE q LIKE ? AND q NOT LIKE 'wiki%' AND q NOT LIKE 'ranime:%' "
                                 "AND q NOT LIKE 'jikan:%' AND q NOT LIKE 'cast:%'" if name == "web_search"
                                 else "SELECT results_json FROM web_cache WHERE q LIKE ?", (pat,)).fetchall()
                failed = sum(1 for r in rows if '"_failed"' in r["results_json"])
                empty = sum(1 for r in rows if r["results_json"] in ("[]", "{}", "null"))
                out[name] = {"cached": len(rows), "failed_today": failed, "nothing_found": empty}
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


def outside_sources(lib, sid, gid=None):
    """Reference material for the AI beyond Shoko's own data: Wikipedia's article lead and r/anime's watch order."""
    out = {}
    names = [lib.series[sid]["name"]] + ([lib.gname(gid)] if gid and lib.named(gid) else [])
    try:
        base = re.sub(r"\s*\(\d{4}\)$", "", names[0])
        w = wikipedia_intro(base)
        if w:
            out["wikipedia"] = w
        pl = wikipedia_plot(base)
        if pl:
            out["wikipedia_plot"] = pl
        r = ranime_watch_order(*names)
        if r:
            out["ranime_watch_order"] = r
    except Exception as e:
        config.diag_log("GROUPS", f"outside sources failed: {str(e)[:120]}")
    return out


def _web(lib, sid, cache):
    """Web snippets from reliable anime sources only, cached 30 days. Two angles: how the entry relates to its
    closest relative, and its place in the watch order."""
    if not config.SEARXNG_URL:
        return None
    from . import clients
    e = lib.edges.get(sid, {})
    rel = sorted(e, key=lambda y: _RANK[e[y]], reverse=True)
    name = lib.series[sid]["name"]
    other = lib.series[rel[0]]["name"] if rel else ""
    queries = [f'"{name}" anime' + (f' "{other}" sequel OR spin-off OR remake' if other else " sequel OR spin-off OR remake"),
               f'"{name}" anime watch order']
    out, seen = [], set()
    now = int(time.time())
    for q in queries:
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS web_cache (q TEXT PRIMARY KEY, results_json TEXT NOT NULL, at INTEGER NOT NULL)")
            r = c.execute("SELECT results_json, at FROM web_cache WHERE q=?", (q,)).fetchone()
        if r and now - r["at"] < WEB_CACHE_DAYS * 86400:
            hits = json.loads(r["results_json"])
        else:
            hits = [h for h in clients.searxng_search(q, cache=cache) if not h.get("error")]
            with db.db_conn() as c:
                c.execute("INSERT OR REPLACE INTO web_cache (q, results_json, at) VALUES (?, ?, ?)", (q, json.dumps(hits), now))
        for h in hits:
            dom = re.sub(r"^https?://(www\.|old\.)?|/.*$", "", h.get("url") or "")
            path = re.sub(r"^https?://(www\.|old\.)?", "", h.get("url") or "")
            if not (any(dom.endswith(t) for t in _TRUSTED) or path.startswith(_TRUSTED_PATHS)) or h.get("url") in seen:
                continue
            seen.add(h.get("url"))
            out.append((0 if "wikipedia" in dom else 1, f"{dom}: {h.get('title', '')[:90]} - {h.get('snippet', '')[:220]}"))
    out.sort(key=lambda t: t[0])
    return [t[1] for t in out[:5]] or None


def _gdesc(lib, gid, limit=14):
    mem = sorted(lib.members.get(gid, ()), key=lambda x: (lib.air(x), x))
    d = {"group_id": gid, "name": lib.gname(gid), "named_by_owner": lib.named(gid),
         "entries": [lib.ent(x) for x in mem[:limit]] + ([f"... +{len(mem) - limit} more"] if len(mem) > limit else [])}
    if lib.note(gid):
        d["owner_note"] = lib.note(gid)
    return d


def _case_context(lib, sid, kind, cands, why, split, cache=None):
    S = lib.series
    ctx = {"series": lib.ent(sid), "why_asked": why, "current_collection": _gdesc(lib, S[sid]["group"]),
           "relations": [f"{lib.rtypes.get(sid, {}).get(y, 'related')}: {lib.ent(y)} (in '{lib.gname(S[y]['group'])}')" for y in lib.edges.get(sid, {})][:16],
           "anilist_relations": [f"{t}: {lib.ent(y)} (in '{lib.gname(S[y]['group'])}')" for y, (k, t) in lib.al_links.get(sid, {}).items()][:10],
           "candidates": [_gdesc(lib, g) for g in cands[:5]], "may_split": bool(split)}
    if split and len(split) > 1:
        ctx["would_split_together"] = [lib.ent(x) for x in split]
    b = _anilist_blurb(lib, sid)
    if b:
        ctx["anilist"] = b
        mr = mal_relations(b.pop("mal_id", None))
        if mr:
            ctx["myanimelist_relations"] = mr
    try:
        mc = main_cast(sid, lib)
        if mc:
            strand = list(split) if split and sid in split else [sid]
            cur = S[sid]["group"]
            ctx["main_cast"] = mc[:8]
            ov = {}
            rest = [y for y in lib.members.get(cur, ()) if y not in strand]
            if rest:
                ov["current_show"] = _overlap_txt(*cast_overlap(strand, rest, lib), lib.gname(cur))
            for g in cands[:5]:
                ov[f"candidate {g}"] = _overlap_txt(*cast_overlap(strand, lib.members.get(g, ()), lib), lib.gname(g))
            ov = {k: v for k, v in ov.items() if v}
            if ov:
                ctx["cast_overlap"] = ov
    except Exception as e:
        config.diag_log("GROUPS", f"cast data unavailable: {str(e)[:120]}")
    w = _web(lib, sid, cache)
    if w:
        ctx["web"] = w
    ctx.update(outside_sources(lib, sid, S[sid]["group"]))
    return ctx


_PRINCIPLES = (
    "You organise an anime library like Western TV. Each Shoko group becomes one Jellyfin show via Shokofin: its series are the "
    "seasons, its films/OVAs/recaps are specials. A series belongs in a show only if it is part of that story's watch order. "
    "Spin-offs (different main characters / own storyline), remakes/reboots, crossovers and parodies are separate shows. "
    "A collection the owner named may be themed on purpose (e.g. 'Alternate Universes') and hold unrelated shows; respect owner notes.\n"
    "SOURCES: each entry shows how Sonarr/Radarr (TVDB/TMDB, i.e. Western TV) lists it: entries in the same Sonarr show are its seasons "
    "and specials; a different Sonarr show is usually a different Western show. AniDB/AniList relations say how stories connect "
    "(titles of related entries you don't own are included). Web snippets come from reliable anime sites; use them to confirm, not to invent. "
    "'wikipedia' is the article's opening (it usually says outright: sequel, spin-off, remake, same universe); 'ranime_watch_order' is "
    "r/anime's human-curated watch order for the franchise (entries listed in one order belong together; entries it lists as separate "
    "or optional are their own show).\n"
    "CAST (most reliable test of the owner's same-cast rule): 'main_cast' and 'cast_overlap' come from AniDB's character lists. "
    "A series whose main characters are mostly the same as a show's continues that show, even when marketed as a 'reboot', "
    "'new project' or listed as an 'alternative' (Higurashi Gou continues Kai with the same leads); a different lead means a "
    "spin-off or a separate show. Only a retelling of the same story from the start (a true remake: Fruits Basket 2019) is "
    "separate despite the same cast. 'wikipedia_plot' says what happens and to whom; 'myanimelist_relations' is MyAnimeList's "
    "own relation list (a second opinion next to AniDB and AniList).\n"
    "RELATION GLOSSARY (AniDB): sequel/prequel = direct continuation; side story = happens during the parent's story; same setting = same "
    "world/timeline, different characters (same universe); alternative setting = same characters, different world/timeline (alternate "
    "universe); alternative version = same characters and setting, story told again differently (remake/version/route); character/other "
    "= shares characters, unrelated story; summary/full story = recap of the other. AniList SPIN_OFF = different leads; ALTERNATIVE = "
    "another version.\n"
    "RULES: only state facts that appear in DATA (relations, AniList, TVDB, web). Never invent a sequel/prequel link; if DATA shows no "
    "link between a series and a collection, do not move it there. Prefer 'keep' when unsure. Follow THE OWNER'S PREFERENCES and past "
    "decisions over relation data.\n")


_model_note = {"used": None, "why": None}


def big_model_wanted():
    return db.get_setting("group_big_model", "false").lower() == "true"


def _pick_model():
    """The reasoning model (with thinking) when you switched it on and RAM allows; else the fast matcher model."""
    from . import clients
    if config.LLM_OPENAI_URL and time.time() >= http_pool._openai_down["until"]:
        # one llama.cpp model answers everything; 'reasoning' just turns its thinking on
        return (config.LLM_OPENAI_MODEL, True, "llama.cpp model with thinking") if big_model_wanted() else (config.LLM_OPENAI_MODEL, False, "llama.cpp model")
    if big_model_wanted():
        ok, why = clients.reason_model_ok()
        if not ok:   # give memory a moment to free up (a transcode or scan finishing), then fall back
            for _ in range(6):
                time.sleep(20)
                ok, why = clients.reason_model_ok()
                if ok:
                    break
        if ok:
            return config.REASON_MODEL, True, why
        return config.OLLAMA_MODEL, False, f"fell back to {config.OLLAMA_MODEL}: {why}"
    return config.OLLAMA_MODEL, False, "reasoning model off"


def _chat(prompt, predict=220):
    from . import clients
    clients.wait_for_vram_budget()
    model, think, why = _pick_model()
    _model_note.update(used=model, why=why)
    def ask(think_now):
        opts = {"temperature": 0.05 if not think_now else 0.3, "num_ctx": config.LLM_NUM_CTX if not think_now else max(config.LLM_NUM_CTX, 16384),
                "num_predict": predict if not think_now else predict + 8000}
        if model == config.REASON_MODEL:
            opts["num_thread"] = clients.cpu_threads()   # the layers that don't fit the GPU run on the pinned cores
        return http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
            "model": model, "stream": False, "think": think_now, "keep_alive": "2m", "format": "json", "options": opts,
            "messages": [{"role": "user", "content": prompt}]}, timeout=180 if not think_now else 1500)
    resp = ask(think)
    txt = ((resp or {}).get("message") or {}).get("content") or ""
    if think and "{" not in txt:
        # it spent its whole budget thinking and never wrote the answer: ask once more for the answer alone
        _model_note["why"] = f"{model}: thinking ran out of room ({(resp or {}).get('eval_count')} tokens); answered without thinking"
        resp = ask(False)
        txt = ((resp or {}).get("message") or {}).get("content") or ""
    i = txt.find("{")
    try:
        j, _ = json.JSONDecoder().raw_decode(txt, i if i >= 0 else 0)
    except ValueError:
        j = _salvage_json(txt)
        if j is None:
            # cut off mid-answer (ran out of tokens): ask once more for the answer alone, with room to finish it
            _model_note["why"] = f"{model}: answer was cut off; asked again without thinking"
            predict = max(predict * 4, 1200)
            resp = ask(False)
            txt = ((resp or {}).get("message") or {}).get("content") or ""
            i = txt.find("{")
            try:
                j, _ = json.JSONDecoder().raw_decode(txt, i if i >= 0 else 0)
            except ValueError:
                j = _salvage_json(txt)
                if j is None:
                    raise
    return j


_SALVAGE = re.compile(r'"(?P<k>[A-Za-z_]+)"\s*:\s*(?P<v>true|false|-?\d+(?:\.\d+)?|"(?:[^"\\]|\\.)*(?:"|$))', re.S)


def _salvage_json(txt):
    """Fields of a JSON answer that was cut off mid-way (simple values only; an unfinished string keeps what was
    written). None unless it holds a decision field."""
    out = {}
    for m in _SALVAGE.finditer(txt or ""):
        k, v = m.group("k"), m.group("v")
        if v in ("true", "false"):
            out[k] = v == "true"
        elif v.startswith('"'):
            out[k] = v[1:-1] if v.endswith('"') and len(v) > 1 else v[1:]
        else:
            out.setdefault(k, float(v) if "." in v else int(v))
    return out if ({"holds", "action"} & set(out)) else None


def _owner_block(about=None):
    past = _feedback_examples(about=about)
    return (f"OWNER'S RULES (always apply): {rules_text()}\n"
            f"OWNER'S PREFERENCES: {preferences()[:1400]}\n"
            + (f"OWNER'S PAST DECISIONS: {json.dumps(past, ensure_ascii=False)[:1600]}\n" if past else ""))


def _ask_case(ctx, about=None):
    opts = '"move" (into a candidate group_id)' + (', "own" (make it a separate show)' if ctx.get("may_split") else "") + ', or "keep"'
    base = (_PRINCIPLES + _owner_block(about) + f"DATA: {json.dumps(ctx, ensure_ascii=False)[:6000]}\n"
            f"Choose {opts}.\n"
            'Respond ONLY with JSON: {"action": "move"|"own"|"keep", "target_group_id": <candidate group_id or 0>, '
            '"confidence": 0-100, "evidence": "the DATA fact you rely on", "reason": "1 short sentence"}')
    j = _chat(base)
    valid = {c.get("group_id") for c in ctx.get("candidates") or []}
    try:
        tgt = int(j.get("target_group_id") or 0)
    except (TypeError, ValueError):
        tgt = 0
    if str(j.get("action") or "").lower() == "move" and tgt not in valid:
        # "move" without a real candidate: usually it meant a separate show. Ask once more, saying what each action does.
        j = _chat(base + f"\nYour previous answer was 'move' to group {tgt}, which is not a candidate "
                  f"(candidates: {sorted(x for x in valid if x) or 'none'}). 'move' only goes into one of those. "
                  + ("To make it a separate show of its own, answer 'own'. " if ctx.get("may_split") else "")
                  + "Otherwise answer 'keep'.")
    return {"action": str(j.get("action") or "keep").lower(), "target": int(j.get("target_group_id") or 0),
            "confidence": max(0, min(100, int(j.get("confidence") or 0))), "reason": str(j.get("reason") or "")[:240],
            "evidence": str(j.get("evidence") or "")[:200]}


def _split_blocker(lib, strand, rest):
    """Why a strand may NOT become its own show, or None. Sharing a TVDB show with the rest always blocks (those are
    seasons of one Western show). AniDB/AniList continuity blocks too, unless TVDB lists the strand as a show of its
    own (e.g. Boruto after Naruto): then it is the owner's call."""
    S = lib.series
    rest_tv = {S[y].get("tvdb") for y in rest if S[y].get("tvdb")}
    strand_tv = {S[x].get("tvdb") for x in strand if S[x].get("tvdb")}
    for x in strand:
        for k, t, _c in lib.ties(x, rest):
            if k != "strong":
                continue
            if t.startswith("same TVDB show"):
                return t
            if not strand_tv or strand_tv & rest_tv:
                return t
    return None


def _untangle_moves(lib, rows):
    """Suggested moves must not chase each other. A move into a group whose only members are themselves moving out
    follows them to where they go (Garo: Vanishing Line -> Crimson Moon -> Garo the Animation). Two entries moving into
    each other's groups (FLCL: Grunge <-> Shoegaze) become one move: the newer into the older."""
    S = lib.series
    out_of = {}   # group -> where its members are suggested to go, when ALL of them move out
    moving = {}
    for r in rows:
        d = json.loads(r[4])
        tgt, sid = d.get("to_group"), d.get("series_id")
        if tgt and not d.get("own") and sid in S:
            for x in (d.get("cluster_ids") or [sid]):
                moving[x] = tgt
    for gid, mem in lib.members.items():
        tg = {moving.get(x) for x in mem}
        if mem and None not in tg and len(tg) == 1:
            out_of[gid] = tg.pop()
    res, drop = [], set()
    for r in rows:
        d = json.loads(r[4])
        tgt, sid = d.get("to_group"), d.get("series_id")
        if tgt and not d.get("own") and sid in S:
            src, hops = S[sid]["group"], 0
            while tgt in out_of and hops < 4:
                nxt = out_of[tgt]
                if nxt == src:   # mutual: keep only the newer moving into the older
                    other = next(iter(lib.members.get(tgt, ())), None)
                    if other is not None and lib.air(sid) < lib.air(other):
                        drop.add(r[0])
                    break
                tgt, hops = nxt, hops + 1
            if r[0] in drop:
                continue
            if tgt != d["to_group"]:
                d.update(to_group=tgt, to_name=lib.gname(tgt))
                r = (r[0], r[1], r[2], r[3] + f" (into '{lib.gname(tgt)}', where its relatives are also going)", json.dumps(d, ensure_ascii=False), r[5])
        res.append(r)
    return res


def _pair_cats(lib, x, y):
    """Link categories between two entries, from AniDB, AniList and TVDB. AniList's SPIN_OFF wins over AniDB's
    prequel/sequel for two series (Konosuba: An Explosion, A Certain Scientific Accelerator)."""
    cats = set()
    for c in (lib.cat.get(x, {}).get(y), lib.al_cat.get(x, {}).get(y), lib.cat.get(y, {}).get(x), lib.al_cat.get(y, {}).get(x)):
        if c:
            cats.add(c)
    if lib.series[x].get("tvdb") and lib.series[x]["tvdb"] == lib.series[y].get("tvdb"):
        cats.add("tvdb")
    if cats & {"continuity", "newshow"} and lib.typ(x) in _SERIES_TYPES and lib.typ(y) in _SERIES_TYPES and lib.al_spinoff(x, y):
        cats = (cats - {"continuity", "newshow"}) | {"spinoff"}
    if "crossover" in cats and any(_VS.search(lib.series[z]["name"]) for z in (x, y)):
        cats = {"crossover"}   # 'X vs Y' stays a crossover even when TVDB files it under one side (Lupin vs Cat's Eye)
    return cats


def ai_track_record():
    """How the AI's suggestions fared with you, and how often the data checks stopped it (Debug Report)."""
    with db.db_conn() as c:
        fx = collections.Counter((r["kind"], r["status"]) for r in c.execute(
            "SELECT kind, status FROM group_fixes WHERE kind IN ('ai', 'ai_split', 'show')"))
        rows = [json.loads(r["verdict_json"]) for r in c.execute("SELECT verdict_json FROM group_ai")]
    applied = sum(v for (k, s), v in fx.items() if s == "applied")
    rejected = sum(v for (k, s), v in fx.items() if s == "dismissed")
    blocked = collections.Counter((v.get("blocked") or "").split(":")[0][:60] for v in rows if v.get("blocked"))
    return {"verdicts": len(rows), "suggested_changes_applied_by_you": applied, "suggested_changes_rejected_by_you": rejected,
            "accuracy_pct": round(100 * applied / (applied + rejected)) if applied + rejected else None,
            "stopped_by_data_checks": sum(blocked.values()), "stopped_why": dict(blocked.most_common(8)),
            "open": sum(v for (k, s), v in fx.items() if s == "proposed"),
            "decided_by_model": dict(collections.Counter(v.get("model") or config.OLLAMA_MODEL for v in rows))}


def reasoning_model_status():
    """For the Debug Report: is the big model on, downloaded, loaded, and is there RAM for it right now."""
    from . import clients
    installed, size, loaded = clients.model_info(config.REASON_MODEL)
    avail, room = clients.mem_available_gb()
    ok, why = clients.reason_model_ok() if installed else (False, "not downloaded")
    return {"on": big_model_wanted(), "model": config.REASON_MODEL, "installed": installed, "size_gb": round(size, 1), "loaded": loaded,
            "ram_free_gb": round(avail, 1) if avail is not None else None, "container_room_gb": round(room, 1) if room is not None else None,
            "usable_now": ok, "why": why, "cpu_threads": clients.cpu_threads(), "last_used": _model_note["used"], "last_note": _model_note["why"]}


def _move_check(lib, x, src, tgt, rules=None):
    """Hard checks on any AI move of x from group src into tgt; returns why it is refused, or None.
    The model often invents relations ('Gundam X is a sequel to Mobile Suit Gundam') and is overconfident, so a move
    only stands when the app's own data backs it and it doesn't undo your own sorting."""
    rules = rules or hard_rules()
    if not tgt or tgt == src or tgt not in lib.members or lib.locked(tgt):
        return "no valid target collection"
    if x in lib.pins:
        return "pinned by you"

    def verdicts(gid):
        out = {}
        for y in lib.members.get(gid, ()):
            if y != x:
                for c in _pair_cats(lib, x, y):
                    out[c] = verdict(c, rules, lib.versions(gid))
        return out
    to_v, here_v = verdicts(tgt), verdicts(src)
    if not to_v:
        return f"nothing in the data links it to '{lib.gname(tgt)}' (the reason given isn't backed by any relation or TVDB show)"
    if all(v == "separate" for v in to_v.values()):
        return "your rule: " + "; ".join(_CAT_TXT[c] for c in sorted(to_v) if c in _CAT_TXT)
    if any(v == "together" for v in here_v.values()):
        return f"it is continuity with its current show '{lib.gname(src)}' ({', '.join(sorted(c for c, v in here_v.items() if v == 'together'))})"
    rank = {"together": 2, "ask": 1, "separate": 0}
    best = lambda vs: max((rank[v] for v in vs.values()), default=-1)
    if best(here_v) >= best(to_v):
        return f"it is tied at least as closely to its current show '{lib.gname(src)}' as to '{lib.gname(tgt)}'; nothing gained by moving it"
    strong_to = any(v == "together" for v in to_v.values())
    if (lib.named(src) or lib.named(tgt)) and not ({c for c, v in to_v.items() if v == "together"} & {"continuity", "tvdb", "samecast"}):
        return (f"you sorted it into '{lib.gname(src)}' yourself" if lib.named(src) else f"'{lib.gname(tgt)}' is a collection you named") \
            + "; only a direct sequel/prequel link or the same TVDB show can justify the AI changing that"
    if lib.named(src) and not strong_to:
        return f"you sorted it into '{lib.gname(src)}' yourself; only a direct continuity link could justify moving it"
    if lib.named(tgt) and not strong_to:
        return f"'{lib.gname(tgt)}' is a collection you named; only a direct continuity link lets the AI add to it"
    return None


_SEPARATE_CATS = {"spinoff", "remake", "altuniverse", "setting", "crossover", "newshow"}


def _cast_blocks_split(lib, strand, rest):
    """Same main cast as the rest of the show and nothing in the data calling it a spin-off, remake, alternate
    universe or other show: it continues that show (the owner's same-cast rule), whatever the marketing says."""
    try:
        shared, n = cast_overlap(strand, rest, lib)
    except Exception:
        return None
    if n < 2 or len(shared) < 2 or len(shared) / n < 0.75:
        return None
    cats = set()
    for x in strand:
        for y in rest:
            cats |= _pair_cats(lib, x, y)
            if lib.al_spinoff(x, y):
                cats.add("spinoff")
    if cats & _SEPARATE_CATS:
        return None
    return f"same main cast as the rest of the show ({len(shared)} of {n}: {', '.join(shared[:5])}); your rule: same cast = same show"


def _cast_blocks_move(lib, x, src, tgt):
    """Moving a series away from the show its main characters lead, into one they don't."""
    try:
        here, n = cast_overlap([x], [y for y in lib.members.get(src, ()) if y != x], lib)
        there, _n = cast_overlap([x], lib.members.get(tgt, ()), lib)
    except Exception:
        return None
    if n >= 2 and len(here) >= 2 and len(here) / n >= 0.75 and len(there) < len(here):
        return f"its main characters lead its current show '{lib.gname(src)}' ({len(here)} of {n}), not '{lib.gname(tgt)}' ({len(there)})"
    return None


def _cast_differs(lib, strand, rest):
    """The split strand's main cast is known and mostly different from the rest of the show: (shared, n) or None."""
    try:
        shared, n = cast_overlap(strand, rest, lib)
    except Exception:
        return None
    if n >= 2 and len(shared) / n <= 0.34:
        return shared, n
    return None


SECOND_VETO_MIN = 60   # a second-check veto needs at least this confidence


def _second_check(ctx, v, about=None, cast_note=None):
    """Devil's advocate: before a change reaches the owner, the model argues the strongest case against it with the
    same data and rules. The change stands only if it survives."""
    what = ("make it a separate show" if v["action"] == "own" else
            f"move it into group {v['target']}" + next((f" ('{c['name']}')" for c in ctx.get("candidates", []) if c.get("group_id") == v["target"]), ""))
    extra = ""
    if cast_note:
        extra = (f"CHECK FACTS (reliable): {cast_note}. " +
                 ("Under the owner's rule a different main cast makes a separate show EVEN WHEN it is a direct sequel/prequel "
                  "or set in the same world; a continuity link alone is NOT an argument against this split. Only argue against "
                  "it if DATA shows the same leads continue.\n" if v["action"] == "own" and "main characters of the moving" in cast_note else
                  "Judge the split as described: the moving series stay together.\n" if v["action"] == "own" else
                  "Under the owner's rule a series belongs with the show its main characters lead.\n"))
    j = _chat(_PRINCIPLES + _owner_block(about) + f"DATA: {json.dumps(ctx, ensure_ascii=False)[:6000]}\n" + extra +
              f"A first reviewer proposed to {what} for '{ctx.get('series')}', because: {v.get('reason')} (evidence: {v.get('evidence')}).\n"
              "Your job: argue the strongest case AGAINST that change using only DATA and the owner's rules (main cast first, "
              "then continuity), then decide whether the change still holds.\n"
              'Respond ONLY with compact JSON, verdict first: {"holds": true|false, "confidence": 0-100, "against": "the strongest counter-argument in 1-2 sentences"}', predict=320)
    holds = j.get("holds")
    holds = holds if isinstance(holds, bool) else str(holds).lower() in ("true", "yes", "1")
    try:
        conf = max(0, min(100, int(float(j.get("confidence") or 0))))
    except (TypeError, ValueError):
        conf = 0
    return holds, str(j.get("against") or "")[:240], conf


def _run_second_check(lib, sid, ctx, v, split, about=None):
    """Second check with the cast evidence it must weigh; a veto needs SECOND_VETO_MIN confidence."""
    note, backed = None, None
    if v["action"] == "own" and split:
        rest = [y for y in lib.members.get(lib.series[sid]["group"], ()) if y not in split]
        moving = [lib.series[x]["name"] for x in split if x in lib.series]
        staying = [lib.series[y]["name"] for y in rest if y in lib.series]
        note = (f"the split moves these series TOGETHER into one new show (they stay together): {'; '.join(moving[:8])}. "
                f"These stay in the current show: {'; '.join(staying[:8]) or 'nothing'}")
        d = _cast_differs(lib, list(split), rest)
        if d:
            note += f". Only {len(d[0])} of {d[1]} main characters of the moving series also lead the series that stay"
            backed = f"main cast differs ({len(d[0])} of {d[1]} shared)"
    elif v["action"] == "move" and v.get("target") is not None:
        src = lib.series[sid]["group"]
        try:
            here, n = cast_overlap([sid], [y for y in lib.members.get(src, ()) if y != sid], lib)
            there, _n = cast_overlap([sid], lib.members.get(v["target"], ()), lib)
        except Exception:
            here, there, n = [], [], 0
        if n >= 2 and len(there) > len(here) and len(there) / n >= 0.75:
            backed = f"{len(there)} of {n} main characters lead the target show ({len(here)} the current one)"
        if n >= 2 and len(there) > len(here):
            note = (f"{len(there)} of {n} main characters of this series also lead the target show, but only {len(here)} lead "
                    "its current show. Where it sits now is not an owner decision unless THE OWNER'S PREFERENCES or notes say so")
    if backed:
        # the owner's same-cast rule decides it outright; the model may not argue it away with continuity
        v["second_check"] = {"holds": True, "against": "", "confidence": 100, "cast_note": note, "skipped": f"cast rule: {backed}"}
        return v
    holds, against, conf = _second_check(ctx, v, about, note)
    v["second_check"] = {"holds": holds, "against": against, "confidence": conf, "cast_note": note}
    if not holds and conf >= SECOND_VETO_MIN:
        v.update(action="keep", blocked=f"second check: {against}")
    return v


def _gate(lib, sid, v, cands, split):
    """Hard checks on a model verdict: it may not act on links the data doesn't have."""
    S = lib.series
    if v["action"] == "move":
        if v["target"] not in cands:
            v.update(action="keep", blocked="picked a collection outside the candidates")
        else:
            why = _move_check(lib, sid, S[sid]["group"], v["target"]) or _cast_blocks_move(lib, sid, S[sid]["group"], v["target"])
            if why:
                v.update(action="keep", blocked=why)
    elif v["action"] == "own":
        if not split:
            v.update(action="keep", blocked="a split wasn't offered for this case")
        else:
            rest = [y for y in lib.members.get(S[sid]["group"], ()) if y not in split]
            why = _split_blocker(lib, split, rest)
            why = f"it is continuity with the rest of the show ({why})" if why else _cast_blocks_split(lib, split, rest)
            if why:
                v.update(action="keep", blocked=why)
    elif v["action"] != "keep":
        v["action"] = "keep"
    return v


def ai_review():
    """Ask the LLM about the taste cases. Verdicts are cached per series, layout, notes and preferences, checked
    against the data, and shown as suggestions you apply yourself (never applied by Auto-Sort)."""
    _ensure_tables()
    config.set_state(progress="Shoko Groups AI: reading series, groups and relations...")
    lib = Library()
    cands = _ai_candidates(lib, analyse(lib))
    lib.anilist_links(list(cands))
    with db.db_conn() as c:
        cache = {r["series_id"]: r["ctx_hash"] for r in c.execute("SELECT series_id, ctx_hash FROM group_ai")}
    order = {"misplaced": 0, "stray": 1, "ambiguous": 2, "tvdb_split": 3, "split": 4, "tvdb": 5, "loose": 6}
    pending = sorted(((sid, v) for sid, v in cands.items() if cache.get(sid) != _case_hash(lib, sid, v[1])),
                     key=lambda t: (order.get(t[1][0], 9), lib.series[t[0]]["name"]))   # likely mistakes first
    todo = pending[:AI_MAX_PER_RUN]
    asked = failed = 0
    from . import clients
    rc = clients.ScanCache()
    try:
        t0 = time.time()
        for n, (sid, (kind, cl, why, split)) in enumerate(todo, 1):
            if time.time() - t0 > AI_TIME_BUDGET_S:
                # the job queue runs one job at a time: an hour-long review held up the Release Hunter and Auto-Guard
                # (a slow LLM while the mover ran). The rest is reviewed next run; reviewed cases are cached.
                break
            config.set_state(progress=f"Shoko Groups AI: {n}/{len(todo)} {lib.series[sid]['name'][:60]}")
            try:
                about = ([sid] + list(split or []), [lib.gname(lib.series[sid]["group"])] + [lib.gname(g) for g in cl],
                         " ".join([lib.series[sid]["name"]] + [lib.gname(g) for g in cl]))
                ctx = _case_context(lib, sid, kind, cl, why, split, rc)
                v = _gate(lib, sid, _ask_case(ctx, about), cl, split)
                if v["action"] != "keep" and SECOND_CHECK:
                    v = _run_second_check(lib, sid, ctx, v, split, about)
                v["kind"] = kind
                v["model"] = _model_note["used"]
                with db.db_conn() as c:
                    c.execute("INSERT OR REPLACE INTO group_ai (series_id, ctx_hash, verdict_json, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                              (sid, _case_hash(lib, sid, cl), json.dumps(v)))
                asked += 1
            except Exception as ex:
                failed += 1
                print(f"[WARN] Groups AI: {lib.series[sid]['name']}: {str(ex)[:120]}")
    finally:
        clients.unload_ollama()
    ok, summary = check()
    left = len(pending) - len(todo)
    msg = (f"AI reviewed {asked} case(s)" + (f" with {_model_note['used']}" if _model_note["used"] else "")
           + (f" ({_model_note['why']})" if _model_note["why"] and "fell back" in _model_note["why"] else "")
           + (f", {failed} failed" if failed else "") + (f", {left} more next run" if left else "") + f". {summary}")
    config.diag_log("GROUPS", msg)
    return ok, msg


# ------------------------------------------------------------------------------- whole-show AI review
_ROLES = ("season", "special", "separate_show", "wrong_show")


def _show_hash(lib, gid):
    mem = sorted(lib.members.get(gid, ()))
    return _ctx_hash("show", gid, mem, lib.note(gid), sorted(lib.pins & set(mem)))


def _show_context(lib, gid):
    S, mem = lib.series, sorted(lib.members.get(gid, ()), key=lambda x: (lib.air(x), x))
    lib.anilist_links(mem)
    outside = collections.Counter()
    rows = []
    for x in mem[:40]:
        inside = [f"{lib.rtypes.get(x, {}).get(y, 'related')}: {S[y]['name']}" for y in lib.edges.get(x, {}) if y in lib.members[gid]]
        inside += [f"{t}: {S[y]['name']}" for y, (k, t) in lib.al_links.get(x, {}).items() if y in lib.members[gid]]
        out_rel = []
        for y in list(lib.edges.get(x, {})) + list(lib.al_links.get(x, {})):
            g2 = S[y]["group"]
            if g2 != gid and not lib.locked(g2):
                outside[g2] += 1
                out_rel.append(f"{lib.rtypes.get(x, {}).get(y) or lib.al_links.get(x, {}).get(y, ('', 'related'))[1]}: {S[y]['name']} (group {g2})")
        r = {"id": x, "entry": lib.ent(x), "links_in_show": inside[:8], "links_elsewhere": out_rel[:5]}
        b = _anilist_blurb(lib, x)
        if b and b.get("about"):
            r["about"] = b["about"][:220]
        if x in lib.pins:
            r["pinned_by_owner"] = True
        rows.append(r)
    g = lib.groups.get(gid) or {}
    cur = int(g.get("preferred") or g.get("main") or 0)
    ctx = {"show": lib.gname(gid), "group_id": gid, "named_by_owner": lib.named(gid), "owner_note": lib.note(gid) or None,
           "current_representative": S[cur]["name"] if cur in S else None, "members": rows,
           "other_collections": [_gdesc(lib, g2, 8) for g2, _ in outside.most_common(6)]}
    if mem:
        ctx.update(outside_sources(lib, cur if cur in S else mem[0], gid))
    return ctx


def ai_review_group(gid):
    """Ask the model to lay out one whole show: each member's role and which entry should represent it."""
    gid = int(gid)
    _ensure_tables()
    lib = Library()
    if gid not in lib.members:
        return False, "That collection has no series (re-run Check Groups)"
    if lib.locked(gid):
        return False, f"'{lib.gname(gid)}' is locked: unlock it to let the AI review it"
    config.set_state(progress=f"Shoko Groups AI: reviewing the whole show '{lib.gname(gid)}'...")
    ctx = _show_context(lib, gid)
    from . import clients
    try:
        mem_ids = sorted(lib.members.get(gid, ()))
        about = (mem_ids, [lib.gname(gid)], " ".join([lib.gname(gid)] + [lib.series[x]["name"] for x in mem_ids[:20]]))
        j = _chat(_PRINCIPLES + _owner_block(about) + f"SHOW: {json.dumps(ctx, ensure_ascii=False)[:9000]}\n"
                  "Lay out this show the Western way. For EVERY member give a role: 'season' (main story, watched in order), 'special' "
                  "(film/OVA/recap/short of this story), 'separate_show' (spin-off, remake or unrelated show that should be its own show), or "
                  "'wrong_show' (belongs in one of other_collections; give its group_id). Pinned members must stay. Also pick the member that "
                  "should represent the show (poster/description): the main entry of the story, not a film or special unless nothing else exists.\n"
                  'Respond ONLY with JSON: {"members": [{"id": <member id>, "role": "season"|"special"|"separate_show"|"wrong_show", '
                  '"target_group_id": <group_id or 0>, "confidence": 0-100, "reason": "short"}], "representative": <member id>, '
                  '"representative_reason": "short", "summary": "1 sentence on how this show is structured"}', predict=1400)
    finally:
        clients.unload_ollama()
    res = _gate_show(lib, gid, j)
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO group_ai_show (group_id, ctx_hash, result_json, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                  (gid, _show_hash(lib, gid), json.dumps(res)))
    check()
    n = sum(1 for m in res["members"].values() if m.get("suggest"))
    return True, f"AI laid out '{lib.gname(gid)}': {res.get('summary') or ''} {n} change(s) suggested" + (", representative suggested" if res.get("main_suggest") else "")


def _gate_show(lib, gid, j):
    mem = lib.members.get(gid, set())
    out = {"summary": str(j.get("summary") or "")[:300], "members": {}}
    for m in j.get("members") or []:
        try:
            x = int(m.get("id"))
        except (TypeError, ValueError):
            continue
        if x not in mem:
            continue
        role = str(m.get("role") or "season").lower()
        role = role if role in _ROLES else "season"
        v = {"role": role, "confidence": max(0, min(100, int(m.get("confidence") or 0))), "reason": str(m.get("reason") or "")[:200]}
        if x in lib.pins and role in ("separate_show", "wrong_show"):
            v["blocked"] = "pinned by you"
        elif role == "wrong_show":
            tgt = int(m.get("target_group_id") or 0)
            why = _move_check(lib, x, gid, tgt)
            if why:
                v["blocked"] = why
            else:
                v["target"] = tgt
        out["members"][x] = v
    # separate shows leave in strands (a spin-off goes with its own seasons); a strand tied by continuity stays
    sep = [x for x, v in out["members"].items() if v["role"] == "separate_show" and not v.get("blocked")]
    rest = [x for x in mem if x not in sep]
    seen = set()
    for x in sorted(sep, key=lambda y: (lib.air(y), y)):
        if x in seen:
            continue
        strand, stack = [], [x]
        seen.add(x)
        while stack:
            y = stack.pop()
            strand.append(y)
            for z in sep:
                if z not in seen and lib.edges.get(y, {}).get(z) == "strong":
                    seen.add(z)
                    stack.append(z)
        why = _split_blocker(lib, strand, [y for y in rest if y not in strand])
        if why:
            for y in strand:
                out["members"][y]["blocked"] = f"continuity with the rest of the show ({why})"
            continue
        if min(out["members"][y]["confidence"] for y in strand) >= AI_MIN_CONF:
            out["members"][strand[0]]["suggest"] = {"own": sorted(strand, key=lambda y: (lib.air(y), y))}
    for x, v in out["members"].items():
        if v.get("target") and not v.get("blocked") and v["confidence"] >= AI_MIN_CONF:
            v["suggest"] = {"move": v["target"]}
    try:
        rep = int(j.get("representative") or 0)
    except (TypeError, ValueError):
        rep = 0
    g = lib.groups.get(gid) or {}
    cur = int(g.get("preferred") or g.get("main") or 0)
    if rep in mem and rep != cur and out["members"].get(rep, {}).get("role", "season") == "season" and lib.typ(rep) in _MAIN_WORTHY:
        out["main_suggest"] = {"series": rep, "reason": str(j.get("representative_reason") or "")[:200]}
    out["representative"] = rep if rep in mem else None
    return out


def _show_results(lib):
    with db.db_conn() as c:
        rows = {r["group_id"]: r for r in c.execute("SELECT group_id, ctx_hash, result_json, updated_at FROM group_ai_show")}
    out = {}
    for gid, r in rows.items():
        if gid in lib.members and r["ctx_hash"] == _show_hash(lib, gid):
            res = json.loads(r["result_json"])
            res["members"] = {int(k): v for k, v in res.get("members", {}).items()}
            res["at"] = r["updated_at"]
            out[gid] = res
    return out


def _case_verdicts(lib, cands):
    with db.db_conn() as c:
        rows = {r["series_id"]: r for r in c.execute("SELECT series_id, ctx_hash, verdict_json FROM group_ai")}
    out = {}
    for sid, (kind, cl, why, _split) in cands.items():
        r = rows.get(sid)
        if r and r["ctx_hash"] == _case_hash(lib, sid, cl):
            out[sid] = json.loads(r["verdict_json"])
    return out


# ------------------------------------------------------------------------------- learning your own fixes
BULK_REGROUP = 40   # more moves than this between two checks = "Recreate All Groups" or similar, not hand fixes


def _learn_manual_moves(lib):
    """Compare groups with the previous check. A series that changed group without this app doing it was moved by
    you in Shoko: remember it as your decision and pin it so no suggestion ever undoes it."""
    with db.db_conn() as c:
        prev = {r["series_id"]: dict(r) for r in c.execute("SELECT * FROM group_state")}
        app = {r["series_id"] for r in c.execute("SELECT series_id FROM group_app_moves")}
    learned = []
    if prev:
        moved = [x for x, s in lib.series.items() if x in prev and prev[x]["group_id"] != s["group"] and x not in app]
        if len(moved) > BULK_REGROUP:
            config.diag_log("GROUPS", f"{len(moved)} series changed group since the last check: looks like a full regroup, not learned as your fixes")
        else:
            pin = db.get_setting("group_learn_pin", "true").lower() != "false"
            for x in moved:
                old, new = prev[x], lib.series[x]
                mates = sorted(lib.members.get(new["group"], ()) - {x})
                note = (f"moving '{new['name']}' from '{old['group_name']}' into '{lib.gname(new['group'])}'"
                        + (f" (with {', '.join(lib.series[y]['name'] for y in mates[:3])})" if mates else " (its own show)"))
                with db.db_conn() as c:
                    c.execute("INSERT INTO group_feedback (decision, note, series_ids, group_names) VALUES (?, ?, ?, ?)",
                              ("you did this yourself in Shoko", note[:400], f",{x},", f"|{old['group_name']}|{lib.gname(new['group'])}|"))
                    if pin:
                        c.execute("INSERT OR REPLACE INTO series_pins (series_id, name) VALUES (?, ?)", (x, new["name"]))
                if pin:
                    lib.pins.add(x)
                learned.append(new["name"])
            if learned:
                config.diag_log("GROUPS", f"Learned {len(learned)} fix(es) you made in Shoko" + (" and pinned them" if pin else "") + ": " + ", ".join(learned[:8]))
    with db.db_conn() as c:
        c.execute("DELETE FROM group_state")
        c.executemany("INSERT INTO group_state (series_id, group_id, group_name, series_name) VALUES (?, ?, ?, ?)",
                      [(x, s["group"], lib.gname(s["group"]), s["name"]) for x, s in lib.series.items()])
        c.execute("DELETE FROM group_app_moves")
    lib.stats["learned_manual_fixes"] = len(learned)
    return learned


def _note_app_moves(ids):
    with db.db_conn() as c:
        c.executemany("INSERT OR REPLACE INTO group_app_moves (series_id) VALUES (?)", [(int(x),) for x in ids])


# ---------------------------------------------------------------------------------------------- check
def check():
    """Analyse Shoko groups and store proposals. Returns (ok, summary)."""
    t0 = time.time()
    _ensure_tables()
    config.set_state(progress="Shoko Groups: reading series, groups and relations...")
    lib = Library()
    S = lib.series
    learned = _learn_manual_moves(lib)
    fixes = analyse(lib)
    cands = _ai_candidates(lib, fixes)
    verdicts = _case_verdicts(lib, cands)
    shows = _show_results(lib)
    rows, n_ai = [], 0

    def detail_of(sid, tgt, cluster=None, evidence=None):
        s = S[sid]
        d = {"series_id": sid, "series": s["name"], "from_group": s["group"], "from_name": lib.gname(s["group"]),
             "to_group": tgt, "to_name": lib.gname(tgt) if tgt and tgt != OWN else None}
        if tgt == OWN:
            d.update(to_group=0, own=True, to_name="its own show")
            if cluster and len(cluster) > 1:
                d.update(cluster_ids=list(cluster), cluster=[S[x]["name"] for x in cluster], to_name=f"its own show ({len(cluster)} entries)")
        elif cluster and len(cluster) > 1:   # a whole show moves into another one
            d.update(cluster_ids=list(cluster), cluster=[S[x]["name"] for x in cluster], series=f"{lib.gname(s['group'])} ({len(cluster)} entries)")
        ev_in = lib.ties_to_group(sid, s["group"]) if s["group"] else []
        ev_to = lib.ties_to_group(sid, tgt) if tgt and tgt != OWN else []
        d["evidence"] = {"for_target": [t[1] for t in (evidence or ev_to)][:5], "for_current": [t[1] for t in ev_in][:5]}
        return d
    for kind, sid, tgt, safe, reason, ev in fixes:
        detail = detail_of(sid, tgt, evidence=ev)
        v = verdicts.get(sid) if kind in ("ambiguous", "stray", "misplaced") else None
        if v:
            if v["action"] in ("move", "own") and v["confidence"] >= AI_MIN_CONF:
                detail = detail_of(sid, v["target"] if v["action"] == "move" else OWN, (cands.get(sid) or (0, 0, 0, None))[3])
            detail["ai"] = v
        key = f"{kind}:{sid}" if kind != "main" else f"main:{tgt}"
        if kind == "main":
            detail.update(to_group=tgt, to_name=lib.gname(tgt))
        rows.append((key, kind, S[sid]["name"], reason, json.dumps(detail, ensure_ascii=False), 1 if safe else 0))
    for sid, v in verdicts.items():
        kind, cl, why, split = cands[sid]
        if kind in ("ambiguous", "stray", "misplaced") or v["action"] not in ("move", "own") or v["confidence"] < AI_MIN_CONF:
            continue
        detail = detail_of(sid, v["target"] if v["action"] == "move" else OWN, split)
        detail["ai"] = v
        rows.append((f"ai:{sid}", "ai_split" if v["action"] == "own" else "ai", S[sid]["name"], why, json.dumps(detail, ensure_ascii=False), 0))
        n_ai += 1
    for kind, first, tgt, comp, why in getattr(lib, "rule_rows", []):
        d = detail_of(first, tgt, comp)
        rows.append((f"{kind}:{first}", kind, S[first]["name"], why, json.dumps(d, ensure_ascii=False), 0))
    rows = _untangle_moves(lib, rows)
    keys = {r[0] for r in rows}
    for gid, res in shows.items():
        for x, v in res["members"].items():
            sg = v.get("suggest") or {}
            ai = {"action": "own" if "own" in sg else "move", "confidence": v["confidence"], "reason": v["reason"], "kind": "show"}
            if "own" in sg and f"ai:{x}" not in keys:
                d = detail_of(x, OWN, sg["own"])
                d["ai"] = ai
                rows.append((f"show:{x}", "ai_split", S[x]["name"], f"Whole-show AI review of '{lib.gname(gid)}': {v['role'].replace('_', ' ')}", json.dumps(d, ensure_ascii=False), 0))
                n_ai += 1
            elif "move" in sg and f"ai:{x}" not in keys:
                d = detail_of(x, sg["move"])
                d["ai"] = ai
                rows.append((f"show:{x}", "ai", S[x]["name"], f"Whole-show AI review of '{lib.gname(gid)}': belongs in another show", json.dumps(d, ensure_ascii=False), 0))
                n_ai += 1
        ms = res.get("main_suggest")
        if ms and ms["series"] in S and f"main:{gid}" not in keys:
            d = detail_of(ms["series"], gid)
            d.update(to_group=gid, to_name=lib.gname(gid), ai={"action": "main", "confidence": 100, "reason": ms["reason"], "kind": "show"})
            rows.append((f"main:{gid}", "main", S[ms["series"]]["name"], f"Whole-show AI review: represent '{lib.gname(gid)}' with its main entry. "
                         "Cosmetic: changes the show's poster and description" + ("" if lib.named(gid) else " (and its automatic name)"), json.dumps(d, ensure_ascii=False), 0))
    with db.db_conn() as c:
        dismissed = {r["fix_key"] for r in c.execute("SELECT fix_key FROM group_fixes WHERE status='dismissed'")}
        # a group change already made (by you, the AI or Auto-Sort) isn't proposed back by another rule: Undo is the way back
        settled = {}
        for r in c.execute("SELECT detail_json FROM group_fixes WHERE status='applied' AND kind != 'main'"):
            d0 = json.loads(r["detail_json"])
            for x in d0.get("cluster_ids") or [d0.get("series_id")]:
                if x is not None:
                    settled[int(x)] = int(d0.get("from_group") or 0)
    rows = [r for r in rows if not (r[1] != "main" and int((json.loads(r[4]) or {}).get("series_id") or -1) in settled
                                    and int((json.loads(r[4]) or {}).get("to_group") or -1) == settled[int(json.loads(r[4])["series_id"])])]
    with db.db_conn() as c:
        c.execute("DELETE FROM group_fixes WHERE status='proposed'")
        c.executemany("INSERT OR IGNORE INTO group_fixes (fix_key, kind, title, reason, detail_json, safe, status) VALUES (?, ?, ?, ?, ?, ?, 'proposed')",
                      [r for r in rows if r[0] not in dismissed])
    n_safe = sum(1 for r in rows if r[5] and r[0] not in dismissed)
    rule_txt = ("using your Shoko grouping settings (excluding " + ", ".join(LABELS.get(x, x) for x in lib.rules.get("excluded") or []) + ")") \
        if lib.rules.get("source") == "shoko" else "using default continuity rules (Shoko settings not readable)"
    waiting = len(cands) - len(verdicts)
    summary = (f"Shoko Groups: {len(S)} series in {len(lib.groups)} groups checked in {round(time.time() - t0)}s {rule_txt}: "
               f"{len(rows)} suggestion(s), {n_safe} safe to apply automatically" + (f", {n_ai} from AI review" if n_ai else "")
               + (f"; {waiting} case(s) waiting for AI Review" if waiting > 0 else "")
               + (f"; {lib.settled} taste case(s) settled by your rules" if getattr(lib, "settled", 0) else "")
               + (f"; learned {len(learned)} fix(es) you made in Shoko" if learned else ""))
    try:
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO group_layout (id, layout_json) VALUES (1, ?)",
                      (json.dumps(_snapshot(lib, shows), ensure_ascii=False, default=str),))
    except Exception as ex:
        print(f"[WARN] Groups layout snapshot failed: {str(ex)[:100]}")
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary, stats=dict(lib.stats))
    config.diag_log("GROUPS", summary + f" [{lib.stats.get('relations')}; {lib.stats.get('bridged', 0)} links through entries you don't own]")
    config.set_state(progress=summary)
    return True, summary


# -------------------------------------------------------------------------------------- layout / view
def _snapshot(lib, shows=None):
    """Every collection with its members, for the Collections view and the Debug Report."""
    S, shows = lib.series, shows or {}
    out = []
    for gid, mem in lib.members.items():
        g = lib.groups.get(gid) or {}
        if not gid or (len(mem) < 2 and not g.get("custom") and gid not in lib.house):
            continue
        res = shows.get(gid) or {}
        main = int(g.get("preferred") or g.get("main") or 0)
        ms = []
        for x in sorted(mem, key=lambda y: (lib.air(y), y)):
            a = lib.anime.get(S[x]["aid"]) or {}
            m = {"id": x, "name": S[x]["name"], "type": a.get("type") or "?", "year": a["air"].year if a.get("air") else None,
                 "tvdb": S[x].get("tvdb"), "tvdb_season": S[x].get("tvdb_season"), "pinned": x in lib.pins, "main": x == main}
            r = res.get("members", {}).get(x)
            if r:
                m["ai_role"] = r["role"]
                m["ai_reason"] = r.get("reason")
                if r.get("blocked"):
                    m["ai_blocked"] = r["blocked"]
            ms.append(m)
        out.append({"id": gid, "name": lib.gname(gid), "named": bool(g.get("custom")), "locked": lib.locked(gid), "note": lib.note(gid),
                    "parent": g.get("parent"), "members": ms, "ai_summary": res.get("summary"), "ai_at": res.get("at")})
    out.sort(key=lambda d: (d["name"] or "").lower())
    singles = sum(1 for gid, mem in lib.members.items() if len(mem) == 1 and not lib.named(gid))
    return {"collections": out, "single_series_auto_groups": singles, "stats": lib.stats}


def layout_snapshot(compact=True):
    """Stored snapshot; compact form for the Debug Report."""
    _ensure_tables()
    with db.db_conn() as c:
        r = c.execute("SELECT layout_json FROM group_layout WHERE id=1").fetchone()
    if not r:
        return None
    snap = json.loads(r["layout_json"])
    if not compact:
        return snap
    cols = []
    for g in snap.get("collections", [])[:400]:
        d = {"group": g["name"], "id": g["id"], "named_by_you": g["named"],
             "series": [f"{m['name']} ({m['type']} {m['year'] or '?'})" + (" [main]" if m.get("main") else "") + (" [pinned]" if m.get("pinned") else "")
                        + (f" [AI: {m['ai_role']}]" if m.get("ai_role") else "") for m in g["members"]][:30]}
        if g.get("locked"):
            d["locked"] = True
        if g.get("note"):
            d["note"] = g["note"][:200]
        if g.get("ai_summary"):
            d["ai_summary"] = g["ai_summary"]
        cols.append(d)
    return {"collections": cols, "collections_total": len(snap.get("collections", [])),
            "single_series_auto_groups": snap.get("single_series_auto_groups"), "stats": snap.get("stats")}


def collections_view():
    snap = layout_snapshot(compact=False) or {"collections": []}
    gs, pins = _house_rules()
    for g in snap["collections"]:   # house rules may have changed since the last check
        h = gs.get(g["id"]) or {}
        g["locked"], g["note"], g["versions"] = bool(h.get("locked")), (h.get("note") or ""), bool(h.get("versions"))
        for m in g["members"]:
            m["pinned"] = m["id"] in pins
    with db.db_conn() as c:
        open_ = collections.Counter()
        for r in c.execute("SELECT detail_json FROM group_fixes WHERE status='proposed'"):
            d = json.loads(r["detail_json"])
            open_[d.get("from_group")] += 1
    for g in snap["collections"]:
        g["open_suggestions"] = open_.get(g["id"], 0)
    return snap


# ------------------------------------------------------------------------------------- house rules
def set_note(gid, note, name=""):
    _ensure_tables()
    with db.db_conn() as c:
        c.execute("INSERT INTO group_settings (group_id, name, note) VALUES (?, ?, ?) ON CONFLICT(group_id) DO UPDATE SET note=excluded.note, "
                  "name=COALESCE(NULLIF(excluded.name,''), group_settings.name), updated_at=CURRENT_TIMESTAMP", (int(gid), name, (note or "").strip()[:1000]))
    return True, "Note saved: the AI reads it for this collection"


def set_lock(gid, on, name=""):
    _ensure_tables()
    with db.db_conn() as c:
        c.execute("INSERT INTO group_settings (group_id, name, locked) VALUES (?, ?, ?) ON CONFLICT(group_id) DO UPDATE SET locked=excluded.locked, "
                  "name=COALESCE(NULLIF(excluded.name,''), group_settings.name), updated_at=CURRENT_TIMESTAMP", (int(gid), name, 1 if on else 0))
        if on:
            c.execute("DELETE FROM group_fixes WHERE status='proposed' AND (json_extract(detail_json,'$.from_group')=? OR json_extract(detail_json,'$.to_group')=?)",
                      (int(gid), int(gid)))
    return True, ("Locked: nothing will be suggested for or into this collection" if on else "Unlocked")


def set_versions(gid, on, name=""):
    """'Keep versions together': remakes/alternate versions linked inside this collection stay one show (Fate/stay night routes)."""
    _ensure_tables()
    with db.db_conn() as c:
        c.execute("INSERT INTO group_settings (group_id, name, versions) VALUES (?, ?, ?) ON CONFLICT(group_id) DO UPDATE SET versions=excluded.versions, "
                  "name=COALESCE(NULLIF(excluded.name,''), group_settings.name), updated_at=CURRENT_TIMESTAMP", (int(gid), name, 1 if on else 0))
        if on:
            c.execute("DELETE FROM group_fixes WHERE status='proposed' AND kind='split' AND json_extract(detail_json,'$.from_group')=?", (int(gid),))
    return True, ("Versions stay together in this collection (remakes/alternate versions won't be split off)" if on else "Versions follow your remake rule again")


def set_pin(sid, on, name=""):
    _ensure_tables()
    with db.db_conn() as c:
        if on:
            c.execute("INSERT OR REPLACE INTO series_pins (series_id, name) VALUES (?, ?)", (int(sid), name))
            c.execute("DELETE FROM group_fixes WHERE status='proposed' AND json_extract(detail_json,'$.series_id')=?", (int(sid),))
        else:
            c.execute("DELETE FROM series_pins WHERE series_id=?", (int(sid),))
    return True, ("Pinned: this series stays where it is" if on else "Unpinned")


def house_rules_summary():
    gs, pins = _house_rules()
    with db.db_conn() as c:
        fb = c.execute("SELECT COUNT(*) FROM group_feedback").fetchone()[0]
        names = {r["series_id"]: r["name"] for r in c.execute("SELECT series_id, name FROM series_pins")}
    return {"locked": [g.get("name") or g["group_id"] for g in gs.values() if g.get("locked")],
            "versions_together": [g.get("name") or g["group_id"] for g in gs.values() if g.get("versions")],
            "notes": {(g.get("name") or str(g["group_id"])): g["note"][:200] for g in gs.values() if g.get("note")},
            "pinned_series": [names.get(p) or p for p in sorted(pins)], "preferences_customised": bool((db.get_setting("group_preferences", "") or "").strip()),
            "feedback_examples": fb, "recent_feedback": _feedback_examples(10), "hard_rules": hard_rules(),
            "pin_my_shoko_fixes": db.get_setting("group_learn_pin", "true").lower() != "false",
            "learned_from_shoko": [r["note"] for r in _learned_rows()]}


def _learned_rows(limit=15):
    _ensure_tables()
    with db.db_conn() as c:
        return [dict(r) for r in c.execute("SELECT note FROM group_feedback WHERE decision='you did this yourself in Shoko' ORDER BY id DESC LIMIT ?", (limit,))]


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
        ids = [int(x) for x in (d.get("cluster_ids") or [d["series_id"]])]
        http_pool.shoko_req("POST", "/api/v3/Group", payload={"SeriesIDs": ids}, timeout=30)
        undo = {"op": "move", "series": d["series_id"], "group": d["from_group"], "also": ids[1:] if len(ids) > 1 else []}
        msg = f"'{d['series']}'" + (f" and {len(ids) - 1} follow-up(s)" if len(ids) > 1 else "") + f" now form their own show (was in '{d['from_name']}')"
    else:
        if not d.get("to_group"):
            return False, "No target group: move it by hand in Shoko"
        ids = [int(x) for x in (d.get("cluster_ids") or [d["series_id"]])]
        for x in ids:
            _move(x, d["to_group"])
        undo = {"op": "move", "series": ids[0], "group": d["from_group"], "also": ids[1:]}
        msg = f"Moved '{d['series']}' into '{d['to_name']}'"
    if r["kind"] != "main":
        _note_app_moves(d.get("cluster_ids") or [d["series_id"]])
    _record_feedback(d, "accepted", r["kind"])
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
            http_pool.shoko_req("POST", "/api/v3/Group", payload={"SeriesIDs": [int(x) for x in [u["series"]] + list(u.get("also") or [])]}, timeout=30)
            msg = f"Moved '{d['series']}' back into a group of its own"
    if u.get("op") != "preferred":
        _note_app_moves([u.get("series") or d["series_id"]] + list(u.get("also") or []))
    _record_feedback(d, "rejected (undone after applying)", r["kind"])
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='undone', updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (fix_key,))
    config.diag_log("GROUPS", msg)
    return True, msg


def dismiss_fix(fix_key, reason=""):
    with db.db_conn() as c:
        r = c.execute("SELECT kind, detail_json FROM group_fixes WHERE fix_key=? AND status='proposed'", (fix_key,)).fetchone()
    if r:
        _record_feedback(json.loads(r["detail_json"]), "rejected", r["kind"], (reason or "").strip()[:200])
    with db.db_conn() as c:
        c.execute("UPDATE group_fixes SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE fix_key=?", (fix_key,))
    return True, "Dismissed" + (" with your reason (the AI learns from it)" if reason else "") + ": it won't be suggested again"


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


AUTO_AI_MIN = 95          # AI verdicts at least this sure are applied by Auto-Sort
AUTO_MAX_PER_RUN = 15


def _auto_ok(r):
    """Which suggestions Auto-Sort may apply by itself: the safe ones; a lone new entry joining the show your rules put it
    in (same cast, its film/OVA/special, TVDB's own show); and AI verdicts at 95%+ that survived the second check.
    Locked collections never get suggestions; anything Auto-Sort applies can be undone and counts as your feedback."""
    d = r.get("detail") or {}
    if r.get("safe"):
        return True
    if r["kind"] in ("join", "tvdb_move") and str(d.get("from_name")) == str(d.get("series")) and d.get("to_group"):
        return True   # alone in a collection of its own (a new entry), moving into an existing show
    ai = d.get("ai")
    if isinstance(ai, str):
        try:
            import ast
            ai = ast.literal_eval(ai)
        except Exception:
            ai = {}
    return r["kind"].startswith("ai") and isinstance(ai, dict) and int(ai.get("confidence") or 0) >= AUTO_AI_MIN


def auto_sort():
    """Scheduled: check, then apply what Auto-Sort may apply on its own (when the setting is on)."""
    if db.get_setting("auto_sort_groups", "false").lower() != "true":
        return True, "Auto-sort is off"
    check()
    rows = [r for r in fix_rows() if r["status"] == "proposed" and _auto_ok(r)][:AUTO_MAX_PER_RUN]
    done = []
    for r in rows:
        try:
            ok, msg = apply_fix(r["fix_key"])
            if ok:
                done.append(msg)
        except Exception as ex:
            print(f"[WARN] Auto-sort {r['fix_key']}: {str(ex)[:120]}")
    msg = f"Auto-sort applied {len(done)} group change(s)" + (": " + "; ".join(done[:6]) if done else "")
    config.diag_log("GROUPS", msg)
    return True, msg
