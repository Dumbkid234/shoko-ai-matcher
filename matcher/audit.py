"""Stage 1 Pre-Rename Grab/Stuck-Queue Guard + Stage 2 Shoko ED2K Audit + Atomic Remapper + AI Task Planner."""
import concurrent.futures
import datetime
import gc
import json
import os
import re
import threading
import time
import urllib.parse

from . import animedb, arrs, clients, config, db, evidence, http_pool, jobs, llm_agent, mappings, origin, parser

_RE_TARGET_SLOT = re.compile(r"Actually belongs in Sonarr S(\d+)E(\d+)", re.I)
_RE_SHOKO_ED2K_LBL = re.compile(r"Shoko ED2K:\s*.+?\|\s*(Episode|Special|Credits|Trailer|Parody|Other)\s+(\d+)\s*-\s*(.*?)\s*\[([0-9-]*)\]\s*\|\|", re.I)
_RE_SE_STRIP = re.compile(r"S\d{1,2}E\d{1,4}(?:\s*[-–]\s*\d{1,4})?(?:\s*[-–]\s*[^\[\(]+)?", re.I)


_RE_TITLE_NOISE = re.compile(
    r"\b(?:s\d{1,2}|season\s*\d+|\d+(?:st|nd|rd|th)\s+season|part\s*\d+|cour\s*\d+|the|a|an|no|wo|ga|wa|to|and|of|tv|"
    r"movie|ova|oad|ona|special|specials|batch|complete|uncensored|bd|bdrip|web|dl|hevc|x264|x265|dual|audio|multi|subs?|"
    r"19\d\d|20\d\d|ii|iii|iv)\b", re.I)



def _names_special(rel, title):
    """The release carries the special's whole title, so it is that one whatever number it has: 'Room Camp - S00E01 - S01S01
    Saunas and Grub and Three-Wheeler Bikes' is Laid-Back Camp's S00E17 'Room Camp: Saunas and Grub and Three-Wheeler Bikes'. -> bool"""
    w = [x for x in parser.norm_title(title or "").split() if not x.isdigit()]
    return len(w) >= 4 and sum(len(x) for x in w) >= 16 and set(w) <= set(parser.norm_title(re.sub(r"[\[\]()._]", " ", rel or "")).split())


def _in_one_piece(rel, title):
    """A short title stands in the release word behind word; of a long one the words are enough. -> bool"""
    flat = lambda t: parser.norm_title(re.sub(r"[\[\]()._]", " ", t or ""))
    return len(flat(title).split()) > 5 or f" {flat(title)} " in f" {flat(rel)} "


def _carries_title(rel, title, show=""):
    """The release says this episode's whole title ('[Anime Time] Pokemon - 1213 - The Road Most Traveled'): whatever show or
    number it goes by, it is this episode. Two words of its own at least, not just the show's name. -> bool"""
    w = set(x for x in parser.norm_title(title or "").split() if not x.isdigit())
    own = w - set(parser.norm_title(show or "").split())
    return (len(own) >= 2 and sum(len(x) for x in own) >= 10 and _in_one_piece(rel, title)
            and w <= set(parser.norm_title(re.sub(r"[\[\]()._]", " ", rel or "")).split()))


def _carries_a_part(rel, title, show=""):
    """_carries_title for a title or one of its halves: "Pikachu's Winter Vacation (Delibird's Dilemma)", 'Act 4 - The Cross-Shaped Wound'. -> bool"""
    return any(_carries_title(rel, t, show) for t in [title or ""] + re.split(r"[:(/]| - ", title or ""))


def _title_tokens(t):
    t = parser.norm_title(t)
    words = [w for w in _RE_TITLE_NOISE.sub(" ", t).split() if len(w) >= 2 or w.isdigit()]
    if any(not w.isdigit() for w in words):
        words = [w for w in words if not w.isdigit()]   # "Ranma 1-2", "Mob Psycho 100": the number isn't the name ("86" is)
    return set(words)


def _compact(t):
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def _word_weight(w, df):
    """Rare words identify a show; words in many titles ('world', 'hunter', 'girl') barely count."""
    n = df.get(w, 0)
    return 1.0 if n <= 2 else 0.5 if n <= 8 else 0.2


def _title_score(rel_title, names, df=None):
    """How well a release's show title matches any of a series' names: 0..1."""
    df = df or {}
    rt, rc = _title_tokens(rel_title), _compact(rel_title)
    best = 0.0
    for n in names:
        if not n:
            continue
        nc = _compact(n)
        if rc and nc and len(min(rc, nc, key=len)) >= 4 and (rc.startswith(nc) or nc.startswith(rc)):
            return 1.0
        nt = _title_tokens(n)
        if rt and nt:
            words = parser.norm_title(n).split()
            if len(nt) == 1 and len(words) > 1 and any(len(w) == 1 for w in words) and f" {' '.join(w for w in words if w not in ('the', 'a', 'an'))} " not in f" {parser.norm_title(rel_title)} ":
                continue   # only 'level' is left of 'Level E', which 'Level 1 Demon Lord and One Room Hero' has too: the whole name then
            if len(nt) == 1 and _word_weight(next(iter(nt)), df) < 1.0 and nt != rt:
                continue   # a one-word name made of a common word ("咲日和 ANIMATION" -> "animation") identifies nothing
            shared = rt & nt
            w_rt, w_nt = sum(_word_weight(w, df) for w in rt), sum(_word_weight(w, df) for w in nt)
            short = rt if w_rt <= w_nt else nt
            wsh = sum(_word_weight(w, df) for w in shared)
            sc = wsh / min(w_rt, w_nt) if min(w_rt, w_nt) else 0.0
            # the shorter title's most distinctive word must be shared ("World Conquest" alone doesn't make Mynoghra InuYasha)
            key = max(short, key=lambda w: (_word_weight(w, df), len(w)))
            if key not in shared:
                sc *= 0.5
            # one shared word only counts for a one-word title ("Shoujo" alone doesn't make Jigoku Shoujo Kageki Shoujo)
            if len(shared) < 2 and min(len(rt), len(nt)) > 1:
                sc *= 0.6
            best = max(best, min(1.0, sc))
    return best


def _title_df():
    """In how many series' titles each word appears (across your whole Sonarr library)."""
    def _build():
        df = {}
        for e in _sonarr_title_library().values():
            words = set()
            for n in [e["title"]] + list(e["alt_titles"]):
                words |= _title_tokens(n)
            for w in words:
                df[w] = df.get(w, 0) + 1
        return df
    return config.ttl_cached("sonarr_title_df", 600, _build)


def _anidb_titles(tvdb_id):
    """Every AniDB title (official, synonyms, short) of the series mapped to a TVDB id, from Shoko."""
    if not tvdb_id:
        return []
    def _run():
        names = []
        try:
            mappings.MAPPINGS.refresh_if_needed()
            for aid in mappings.MAPPINGS.lookup(tvdb_id=int(tvdb_id))[:6]:
                try:
                    a = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}", timeout=10)
                except Exception:
                    # not in Shoko yet: the offline database knows that 'Samurai Harem' is 'Asu no Yoichi!'
                    from . import animedb
                    a = animedb.by_id(anidb_id=int(aid)) or {}
                    names += [a.get("title") or ""] + list(a.get("synonyms") or [])
                    continue
                names += [t.get("Name") for t in (a.get("Titles") or []) if t.get("Name")] + [a.get("Title") or ""]
        except Exception:
            pass
        return names
    return config.ttl_cached(f"anidb_titles:{int(tvdb_id)}", 86400, _run)


def _sonarr_title_library():
    """{title: {"title", "alt_titles"}} for every Sonarr series (all alternate titles, unlike the trimmed hints)."""
    def _build():
        return {x.get("title") or "": {"title": x.get("title") or "", "tvdb_id": x.get("tvdbId"),
                                       "alt_titles": [a.get("title") for a in x.get("alternateTitles") or [] if a.get("title")]}
                for x in clients.sonarr_series_list()}
    return config.ttl_cached("sonarr_title_library", 600, _build)


def _own_season(tvdb, aid):
    """The season of this show that is this AniDB entry, where no mapping list says so. -> season or None"""
    if not tvdb or not aid:
        return None
    from . import hunter
    return hunter.own_entries(tvdb).get(int(aid))


_RE_NO_SHOW_TITLE = re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:\d{1,4}\s*[.\-:]\s*(?=[^\W\d_]|[(\[\'])|ep(?:isode)?\b|e\d|s\d+(?:e|ova|oad|sp)|sp\d|ova\b|oad\b|special\b|movie\b)", re.I)


def _abbrev_of(token, title):
    """'wolrai' / 'sam7' / 'dta' built from the starts of consecutive words of a title ('Wolf's Rain', 'Samurai 7',
    'Danganronpa The Animation')."""
    words = [w for w in parser.norm_title(title).split() if len(w) >= 2 or w.isdigit()]
    if len(token) < 3 or len(words) < 2:
        return False
    # at least two words must be used: counting from where the walk started, not from the title's first word ('side'
    # is the one word 'Side' of 'Saki Episode of Side A', so 'Magia Record ... Side Story' scored 1.0 as Saki)
    def walk(t, i, n):
        if not t:
            return n >= 2
        if i >= len(words):
            return False
        w = words[i]
        return any(walk(t[k:], i + 1, n + 1) for k in range(min(len(w), len(t)), 0, -1) if t[:k] == w[:k])
    return any(walk(token, i, 0) for i in range(len(words)))


def _group_shorthand(name, titles):
    """'anihls-yow.e18.1080p.webrip': a group, a dash and the start of the show's first word. It names no other show; taken as
    one it sent 24 sure Yowamushi Pedal files to the review list. -> bool"""
    m = re.match(r"^[a-z0-9]{3,12}-([a-z]{3,8})\d{0,3}(?:[._ -]|$)", parser.basename(str(name or "")))
    return bool(m) and any(w.startswith(m.group(1)) for t in titles if t for w in parser.norm_title(t).split()[:1])


def _release_show_title(release_title):
    """The show title a release/file name carries, or '' when it carries none ('23. Paradise', '[WBDP] 10 - Title')."""
    base = parser.basename(str(release_title or ""))
    if _RE_NO_SHOW_TITLE.match(base):
        return ""
    rel_t = (parser.parse_anime_filename(release_title or "").get("title") or "").strip()
    return rel_t if _title_tokens(rel_t) else ""


def release_title_score(release_title, target):
    """How surely a release names this show (its titles, AniDB titles, group abbreviations): 0..1; None if the
    name carries no show title."""
    rel_t = _release_show_title(release_title)
    if not rel_t:
        return None
    names = [target.get("title") or ""] + list(target.get("alt_titles") or [])
    if any(_abbrev_of(t, n) for t in _title_tokens(rel_t) for n in names if n) or _group_shorthand(release_title, names):
        return 1.0   # a group's abbreviation of this show ('anihls-wolrai' = Wolf's Rain)
    df = _title_df()
    mine = _title_score(rel_t, names, df)
    if mine < 0.5 and target.get("tvdb_id"):
        # Sonarr's alternate titles miss many romaji names: AniDB's title list decides before anything is flagged
        mine = max(mine, _title_score(rel_t, _anidb_titles(target.get("tvdb_id")), df))
    return mine


def release_names_other_show(release_title, target, library=None, episodes=None):
    """Does a release name a different show than the series it was grabbed or imported for?
    target / library entries: {"title", "alt_titles"}. -> (severity, reason): ('blatant'|'warn'|'', text)"""
    mine = release_title_score(release_title, target)
    if mine is None or mine >= 0.5 or (len(episodes or []) == 1 and _carries_a_part(release_title, episodes[0].get("title"), target.get("title"))):
        return "", ""
    rel_t = _release_show_title(release_title)
    df = _title_df()
    other, other_name = 0.0, ""
    for s in library or []:
        if (s.get("title") or "") == (target.get("title") or ""):
            continue
        sc = _title_score(rel_t, [s.get("title") or ""] + list(s.get("alt_titles") or []), df)
        if sc > other:
            other, other_name = sc, s.get("title") or ""
    if other >= 0.8:
        return "blatant", f"Release names '{rel_t}', which is your series '{other_name}', not '{target.get('title')}'"
    if mine == 0 and len(_title_tokens(rel_t)) >= 2:
        # a pack named by episode titles only ('01 Ryoko Resurrected' for Tenchi Muyo! Ryo-Ohki S01E01): the name is
        # this slot's own episode, not another show
        bare = re.sub(r"^\s*\d{1,3}(?:\.\d)?\s*[-._ ]+\s*", "", rel_t)
        if any(parser.titles_genuinely_match(bare, str(e.get("title") or "")) or parser.titles_genuinely_match(rel_t, str(e.get("title") or ""))
               for e in episodes or [] if e.get("title")):
            return "", ""
        glued = re.sub(r"[^a-z0-9]", "", rel_t.lower())
        if any(len(w) >= 5 and w in glued for t in [target.get("title")] + list(target.get("alt_titles") or []) for w in _title_tokens(t or "")):
            return "", ""      # a scene file name in one piece ('deranged-lupin3rd')
        return "warn", f"Release title '{rel_t}' shares no words with '{target.get('title')}' or its alternate titles"
    return "", ""


def _known_names(arr_type, parent):
    """Every title and (for a film) year Sonarr/Radarr and AniDB know the target by. -> ([titles], {years})"""
    pid = int(parent.get("id") or 0)
    full = (http_pool.arr_req(arr_type, "GET", f"/api/v3/{'movie' if arr_type == 'radarr' else 'series'}/{pid}", timeout=30) or {}) if pid else dict(parent)
    names = [full.get("title"), full.get("originalTitle")] + [a.get("title") for a in full.get("alternateTitles") or []]
    if arr_type == "sonarr":
        names += list(_anidb_titles(full.get("tvdbId")) or [])
    return [n for n in dict.fromkeys(names) if n], movie_years(full) if arr_type == "radarr" else set()


def movie_years(m):
    """The years a film is named with: Radarr's own, its secondary year and any earlier release in its dates. TMDB dates
    Robot Carnival by its US release (1991), every release says 1987. -> {year}"""
    m = m or {}
    main = int(m.get("year") or 0)
    ys = {int(str(m[k])[:4]) for k in ("inCinemas", "digitalRelease", "physicalRelease") if str(m.get(k) or "")[:4].isdigit()}
    return ({main} | {y for y in ys | {int(m.get("secondaryYear") or 0)} if 1900 < y < main}) - {0}


def _name_words(name):
    """The words of a release's name, group and all, without its extension and what an indexer adds in brackets at the end"""
    n = parser.basename(str(name or "").strip())
    n = re.sub(r"\.(?:mkv|mp4|avi|nzb|ts)\b.*$", "", n, flags=re.I)
    n = re.sub(r"(?<![\d.])(\d{1,3})\.5(?!\d)", r"\1half", n)    # episode 12.5 is not episode 12
    return set(re.sub(r"[^a-z0-9]+", " ", n.lower()).split())


def _group_tag(name):
    """'... x264 -NanDesuKa (CR).mkv (Japanese Dub)' -> 'nandesuka', '[Moozzi2] ...' -> 'moozzi2'"""
    m = re.match(r"\s*\[([^\]]{2,40})\]", str(name or "")) or re.search(r"-\s?([A-Za-z][A-Za-z0-9]{2,20})(?=\s*(?:\(|\.\w{2,4}\b|$))", str(name or ""))
    return m.group(1).lower() if m else ""


def _removed_before(rel, title, eps, rows=None):
    """This very release was in this very episode and was removed because it is something else: a blocklist only knows the
    one indexer's copy, and 'Saint Seiya - S03E04 - NanDesuKa' came back from the next one in the same minute, again and
    again. -> the reason of then or ''"""
    if len(eps or []) != 1 or eps[0].get("season") is None or eps[0].get("episode") is None:
        return ""
    slot, words = f"S{int(eps[0]['season']):02d}E{int(eps[0]['episode']):02d}", _name_words(rel)
    if len(words) < 4:
        return ""
    if rows is None:
        with db.db_conn() as c:
            rows = [tuple(r) for r in c.execute("SELECT target_label, actual_label, reason FROM arr_audits WHERE arr_type='sonarr' AND stage='post_hash' AND status='deleted' "
                                                "AND title=? AND target_label LIKE ?", (title or "", slot + "%"))]
        with db.db_conn() as c:     # a remake's episode removed next door: the group's others are the remake too
            rows += [(re.sub(r"E\d+", slot[3:], r[0]), re.sub(r"(?i)(S\d+)E\d+", r"\1" + slot[3:], r[1] or ""), r[2]) for r in c.execute(
                "SELECT target_label, actual_label, reason FROM arr_audits WHERE arr_type='sonarr' AND audit_key LIKE 'remake:%' AND status='deleted' AND title=? AND target_label LIKE ?",
                (title or "", slot[:3] + "E%"))]
    doubtful = 0
    for lbl, was, why in rows:
        was = re.search(r"Pre-import:\s*(.+)$", was or "")[1] if "Pre-import:" in (was or "") else was
        w = _name_words(was)
        both = len(w & words) / (len(w | words) or 1)
        if any(re.fullmatch(r"\d{1,4}(?:half)?", x) for x in w ^ words):
            continue    # another episode number
        if len(w) >= 4 and (both >= 0.85 or both >= 0.7 and _group_tag(was) and _group_tag(was) == _group_tag(rel)):   # the same with 'MULTi' for 'DUAL'
            if not re.match(r"(?:Wrong Duplicate|Shoko ED2K aired)", why or ""):
                return (why or "wrong file")[:160]
            doubtful += 1       # a matter of which number an episode has, and that was sometimes ours to correct: only the second time
            if doubtful >= 2:
                return (why or "wrong file")[:160]
    return ""


def _is_an_ova_series(title):
    """The show itself is an OVA ('Key the Metal Idol'): the word in a release's name says nothing against its episodes. -> bool"""
    try:
        from . import animedb
        kinds = {str(h.get("type") or "").upper() for h in animedb.lookup_title(title or "")}
    except Exception:
        return False
    return "OVA" in kinds and "TV" not in kinds


def _season_it_says(rel, eps, parsed, target_ids):
    """The season a release's own name says, when that can't be the one it was grabbed for: '[Cleo] Gundam 00 Second Season - 08' for
    S01E08, 'Hidamari Sketch X 365 Ep 07' for S01E07, 'Star Blazers S01 - The Bolar Wars'. -> reason or ''"""
    sns = {int(e.get("season") or 0) for e in eps}
    if len(sns) != 1 or 0 in sns:
        return ""
    sn = sns.pop()
    from . import hunter
    ser = next((x for x in clients.sonarr_series_list() if int(x.get("tvdbId") or 0) == int((target_ids or {}).get("tvdb_id") or -1)), None)
    if not ser:
        return ""
    have = {int(x.get("seasonNumber") or 0) for x in ser.get("seasons") or []}
    own = hunter._own_title_season(rel, ser)
    num = parsed.get("episode")
    if hunter._numbered_title_season(rel, ser) not in (None, sn):
        return f"The release is made for season {own}, by its own title, not season {sn}"
    if len(eps) == 1 and num and num == eps[0].get("absolute") != eps[0].get("episode"):
        return ""   # counted through all seasons: 'Tenchi Muyo! Ryo-Ohki OVA - 22' is S04E02
    if own and own != sn:
        return f"The release is made for season {own}, by its own title, not season {sn}"
    # TVDB may count two AniDB seasons as one, so the words alone prove it only for the same number in season 1
    word = hunter._named_season(rel) or (hunter._season_tag(rel) if parsed.get("season") is None else None) or (parsed.get("season") if re.search(r"[a-z!?][ ._][2-9]-0\d", rel, re.I) else None)
    if word and word > 1 and sn == 1 and word in have and len(eps) == 1 and parsed.get("episode") == eps[0].get("episode"):
        return f"The release is made for season {word}, not season 1"
    return ""


def _regular_episodes(target_ids):
    """Every regular episode of the show, as Sonarr has them. -> [episode]"""
    ser = next((x for x in clients.sonarr_series_list() if int(x.get("tvdbId") or 0) == int((target_ids or {}).get("tvdb_id") or -1)), None)
    if not ser or not ser.get("id"):
        return []
    return [e for e in config.ttl_cached(f"sonarr_eps:{int(ser['id'])}", 600, lambda: http_pool.arr_req(
        "sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or []) if int(e.get("seasonNumber") or 0) > 0]


def _names_of(s):
    """Every name of a Sonarr series, without a year. -> {normalised}"""
    out = {parser.norm_title(re.sub(r"\s*\(\d{4}\).*$", "", t or "")) for t in [s.get("title")] + [a.get("title") for a in s.get("alternateTitles") or []]}
    return {n for n in out if len(n) >= 4 and re.search("[a-z]{3}", n)}


def _other_by_its_name(rel, eps, target_ids, library, all_eps):
    """Three ways a name gives away that it isn't this episode, when number and show seem right:
    - a pack as long as the remake's season: '[New-raws] Urusei Yatsura S2E01-23' (1981's season 2 has 52, the remake's 23);
    - it goes on into another anime's title: 'Hokuto.no.Ken-Legends.of.the.Dark.King-S01E12';
    - it carries the title of another episode: 'Urusei.Yatsura.S01E20.Pitter-Patter.Christmas.Eve.Part.2' is S01E10.
    -> reason or ''"""
    mine = next((s for s in library if int(s.get("tvdbId") or 0) == int((target_ids or {}).get("tvdb_id") or -1)), None)
    sns = {int(e.get("season") or 0) for e in eps}
    if not mine or len(sns) != 1 or 0 in sns:
        return ""
    sn = sns.pop()
    flat = re.sub(r"^\s*\[[^\]]*\][\s.]*", "", parser.bracket_group(rel))
    if " " not in flat.strip() or flat.count(".") > 4:
        flat = re.sub(r"(?<=\w)-(?=\w)", " - ", re.sub(r"[._]", " ", flat))
    size = lambda s: next((int((x.get("statistics") or {}).get("totalEpisodeCount") or 0) for x in s.get("seasons") or [] if int(x.get("seasonNumber") or 0) == sn), 0)
    names = _names_of(mine)
    m = re.search(r"\bS0*(\d{1,2})\s?E?\(?0*1\s?[-~]\s?E?0*(\d{1,3})\b", flat, re.I)
    if m and int(m[1]) == sn and size(mine) and int(m[2]) < size(mine):
        for s in library:
            if s is not mine and names & _names_of(s) and size(s) == int(m[2]):
                return f"The release is the show of the same name from {s.get('year')}: its season {sn} has {m[2]} episodes, this one's {size(mine)}"
    # '[HorribleSubs] Digimon Adventure - 05' isn't the show of 1999: these groups only ever had what was on at the time
    last = str(mine.get("lastAired") or mine.get("previousAiring") or mine.get("year") or "")[:4]
    g = re.match(r"\s*\[?(HorribleSubs|SubsPlease|Erai-raws)\b\]?[\s._]*(.+?)[\s._]+-[\s._]+(?:S0?1E)?0*(\d{1,4})(?:v\d)?\b", str(rel or ""), re.I)
    if g and len(eps) == 1 and last.isdigit() and int(last) < 2009 and not re.search(r"(?<!\d)(?:19[5-9]\d|200\d)(?!\d)|\bS\d{1,2}", g[2]):
        said = parser.norm_title(re.sub(r"[._]", " ", g[2]))
        for x in animedb.lookup_title(said) if said in names or said in {parser.norm_title(t) for t in _anidb_titles(mine.get("tvdbId")) or [] if isinstance(t, str)} else []:
            if int(x.get("year") or 0) >= 2009 and x.get("type") in ("TV", "ONA") and int(x.get("episodes") or 9999) >= int(g[3]) and int(x.get("anidb_id") or 0) not in hunter_entries(mine):
                return f"Release is named for another anime: '{x['title']}' ({x.get('year')}), not {mine.get('title')}"
    # 'Nanoha EXGV - 10': short for another show of yours that carries the same name, 'Nanoha EXCEEDS Gun Blaze Vengeance'
    first = parser.norm_title(re.split(r"\s-\s*\d|[\[(]|\sS\d", flat)[0])
    near = max((n for n in names if first.startswith(n + " ")), key=len, default="")
    short = first[len(near):].strip() if near and first not in names else ""
    if 3 <= len(short) <= 6 and " " not in short and short.isalpha() and not re.fullmatch(r"[ivx]+", short):
        for s in library:
            for n in (_names_of(s) if s is not mine else ()):
                more = next((n[len(o):].strip() for o in names if n.startswith(o + " ")), "")
                it = iter(more.replace(" ", ""))
                if len(more.split()) >= 2 and more[0] == short[0] and all(c in it for c in short) and short not in more.split():
                    return f"Release is named for another anime: '{s.get('title')}' ({s.get('year')}), not {mine.get('title')}"
    from . import hunter
    if len(eps) > 1 or not parser.parse_anime_filename(rel).get("episode"):
        film = hunter._a_film_by_name(rel, mine, sn)
        if film:
            return f"The release is a film by its own name, '{film}', not season {sn}"
    # an indexer's own 'S01' in a film's name: 'Dragon Ball Z S01  - Battle of Gods (Theatrical Cut)'
    m = re.search(r"\sS\d{1,2}\s+-\s+(?=[A-Za-z])", flat)
    if m:
        whole = parser.norm_title(flat[:m.start()] + " " + re.split(r"[\[(]", flat[m.end():])[0])
        if whole not in names and any(whole.startswith(n + " ") for n in names):
            hits = [x for x in animedb.lookup_title(whole) if x.get("anidb_id")]
            if hits and not {int(x["anidb_id"]) for x in hits} & hunter_entries(mine):
                return f"Release is named for another anime: '{hits[0]['title']}' ({hits[0].get('year')}), not {mine.get('title')}"
    m = re.search(r"\s-?\s*S\d{1,2}(?:\s?E(\d{1,4}))?\b", flat, re.I)
    if not m:
        return ""
    head = parser.norm_title(flat[:m.start()])
    own = max((n for n in names if head.startswith(n + " ")), key=len, default="")
    rest = head[len(own):].strip() if own and head not in names else ""
    if len(rest.split()) >= 3 and len(rest) >= 12:
        ours = {int(x["anidb_id"]) for n in [mine.get("title")] + [a.get("title") for a in mine.get("alternateTitles") or []] for x in animedb.lookup_title(n or "") if x.get("anidb_id")}
        seasons = set(hunter_entries(mine))
        # a name of the show itself behind the other one: 'Nijigasaki High School Idol Club Love Live Nijigasaki Gakuen School Idol Doukoukai'
        same = rest in names or any(x.get("anidb_id") and int(x["anidb_id"]) in ours | seasons for x in animedb.lookup_title(rest))
        for x in [] if same else animedb.lookup_title(rest) + animedb.longer_titles(rest):
            if x.get("anidb_id") and int(x["anidb_id"]) not in ours | seasons:
                return f"Release is named for another anime: '{x['title']}' ({x.get('year')}), not {mine.get('title')}"
    if m[1] and len(eps) == 1 and int(m[1]) == int(eps[0].get("episode") or 0):
        tail = parser.norm_title(re.split(r"\b(?:\d{3,4}p|WEB|BluRay|BD|DVD|HDTV|REPACK)\b|[\[(]", flat[m.end():])[0])
        parts = lambda t: {p for p in (parser.norm_title(x) for x in [t or ""] + re.split(r"\s/\s", t or "")) if len(p) >= 12 and len(p.split()) >= 2}
        here = parts(eps[0].get("title"))
        if len(tail) >= 12 and here and not any(w in tail for w in {y for p in here for y in p.split() if len(y) >= 5}):
            hit = [e for e in all_eps if any(tail == p or tail.startswith(p + " ") for p in parts(e.get("title")))]
            if len(hit) == 1 and (int(hit[0]["seasonNumber"]), int(hit[0]["episodeNumber"])) != (sn, int(m[1])):
                return f"The release's name has the title of S{int(hit[0]['seasonNumber']):02d}E{int(hit[0]['episodeNumber']):02d}, '{hit[0]['title']}'"
    return ""


def hunter_entries(ser):
    """The AniDB ids this show's seasons are. -> {anidb id}"""
    out = set()
    try:
        mappings.MAPPINGS.refresh_if_needed()
        for x in ser.get("seasons") or []:
            for h in mappings.MAPPINGS.resolve_episode(tvdb_id=ser.get("tvdbId"), season=int(x.get("seasonNumber") or 0), episode=1, media_type="show") or []:
                out.add(int(h[0]))
    except Exception:
        pass
    return out


def _named_just_so(name, shows):
    """The release carries the show's name and nothing else: 'Jormungand Perfect Order - 03' counts from its own 1, and that
    name is among the show's other titles. -> bool"""
    flat = lambda t: parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", str(t or "")))
    return bool(flat(name)) and flat(name) in {flat(x) for x in shows}


def _made_for_season(rel_yr, own, others):
    """'Tenchi Muyo! GXP - Paradise Begins Arc (2023) - S01E01' is TVDB's season 2 of a show from 2002: a year in brackets that is far
    from this season's and exactly another's. own / others: {years}, {season: {years}}. -> season or None"""
    if not own or min(abs(rel_yr - y) for y in own) < 3:
        return None
    return next((n for n, ys in sorted(others.items()) if rel_yr in ys), None)


def _season_years(target_ids, eps, others=False):
    """The years the season of these episodes ran (others: of every other regular season). -> {int} or {season: {int}}"""
    try:
        ser = next((x for x in clients.sonarr_series_list() if int(x.get("tvdbId") or 0) == int((target_ids or {}).get("tvdb_id") or -1)), None)
        sns = {int(e.get("season") or 0) for e in eps} - {0}
        if not ser or not sns:
            return set()
        if others:
            out = {}
            for e in config.ttl_cached(f"sonarr_eps:{int(ser['id'])}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or []):
                if int(e.get("seasonNumber") or 0) not in sns | {0} and str(e.get("airDate") or "")[:4].isdigit():
                    out.setdefault(int(e["seasonNumber"]), set()).add(int(str(e["airDate"])[:4]))
            return out
        return {int(str(e.get("airDate"))[:4]) for e in config.ttl_cached(
            f"sonarr_eps:{int(ser['id'])}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or [])
            if int(e.get("seasonNumber") or 0) in sns and str(e.get("airDate") or "")[:4].isdigit()}
    except Exception:
        return {} if others else set()


def with_spaces(rel):
    """A fansub name an indexer wrote with dots, as it was: '[Erai-raws].Diamond.no.Ace-Act.II.Second.Season.Part.2-07.[1080p...'
    read as 'Diamond no Ace-Act II Second Season Part', so the guard let through what it refused with spaces. -> name"""
    t = parser.bracket_group(rel)
    if not re.match(r"\[[^\]]+\]\.\S+$", t.split("  (released as")[0]) or t.count(".") < 3:
        return t
    out = "".join(x if x.startswith("[") else re.sub(r"-(\d{1,4}(?:v\d)?)(?=[\s.]|$)", r" - \1", x).replace(".", " ") for x in re.split(r"(\[[^\]]*\])", t))
    return re.sub(r"\s+", " ", out).strip()


_RE_A_FILM = re.compile(r"\b(?:the[\s._-]+)?(?:movie|film|gekijou?[\s._-]?ban)\b", re.I)


def _film_or_other_part(rel, eps, target_title, title_ctx):
    """One regular episode was asked for and the release's own name is a film ('Hunter x Hunter -The Movie 1- Phantom Rouge', 12.7 GB,
    went over episode 1), or another part of the franchise by a numeral of its own ('Lupin III (IV) - Episode 06' for the 1971
    show). -> reason or ''"""
    if len(eps) != 1 or int(eps[0].get("season") or 0) < 1:
        return ""
    if _RE_A_FILM.search(rel) and not _RE_A_FILM.search(title_ctx) and not re.search(r"\bS\d{1,2}[\s._]?E\d", rel, re.I):
        return "The release is a film by its own name, not an episode"
    m = re.match(r"^(?:\[[^\]]*\]\s*)*(.+?)\s*\((II|III|IV|V|VI|VII|VIII)\)", rel)
    if m and parser.norm_title(m.group(1)) == parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", target_title or "")) \
            and {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}[m.group(2)] != int(eps[0]["season"]):
        return f"The release is part {m.group(2)} of the franchise, not {target_title} season {int(eps[0]['season'])}"
    return ""


def evaluate_grab_rules(arr_type, release_title, target_title, target_year=None, target_ids=None, episodes=None, movie_meta=None, already_out=False):
    """Evaluate a pre-rename grab or queue item. Returns (severity, reason_str): '', 'warn', or 'blatant'."""
    release_title = with_spaces(release_title)
    rel = (release_title or "").strip()
    if not rel:
        return "", ""
    today = datetime.date.today()
    blatant, warns = [], []
    parsed = parser.parse_anime_filename(rel)
    is_bd = parsed["is_bluray"]
    eps = episodes or []
    is_batch = (len(eps) > 1) or bool(parser._RE_MULTI_EP.search(rel)) or (arr_type == "sonarr" and bool(re.search(r"\bS\d{1,2}\b(?!E\d)", rel, re.I)) and not parser._RE_SE.search(rel))
    title_ctx = (target_title or "") + " " + " ".join((target_ids or {}).get("alt_titles") or [])
    # the episodes' own titles too: 'Lady Tsunade's Marriage Interview' (Rock Lee S01E50) is an episode, not a promo
    title_ctx += " " + " ".join(str(e.get("title") or "") for e in (episodes or [])[:6])

    if arr_type == "sonarr":
        try:
            was = _removed_before(rel, target_title, eps)
            if was:
                blatant.append(f"This release was removed from this episode before: {was}")
        except Exception as rx:
            print(f"[WARN] Removed-before check failed: {rx}")

        said = _film_or_other_part(with_spaces(hunter_original_title(rel)), eps, target_title, title_ctx)
        if said:
            blatant.append(said)

    # 1. Explicit ID tag contradiction
    src_ids = parser.extract_path_ids(rel)
    for k in ("tvdb_id", "tmdb_id", "imdb_id"):
        if src_ids.get(k) and (target_ids or {}).get(k) and str(src_ids[k]).lower() != str(target_ids[k]).lower():
            blatant.append(f"Release tag {k}={src_ids[k]} contradicts {arr_type} {k}={target_ids[k]}")

    # 1b. The release is named for ANOTHER anime: its show name is the main title of an anime from another year,
    # none of them the target's or its episodes' years ('Saint.Seiya.Omega.S02' (2012) grabbed for Saint Seiya S02,
    # the 1988 Asgard arc). Regular episodes only: specials can be crossovers with their own AniDB entry.
    if arr_type == "sonarr" and eps and all(int(e.get("season") or 0) > 0 for e in eps):
        try:
            # the show name ends at a season tag ('Saint Seiya Omega S02 MULTi' -> 'Saint Seiya Omega')
            nt = parser.norm_title(re.split(r"\b(?:S\d{1,2}|Season\s*\d+)\b", parsed.get("title") or "", maxsplit=1, flags=re.I)[0])
            hits = [h for h in animedb.lookup_title(nt, limit=12) if h.get("year")]   # any exact name of an entry
            years = {int(target_year or 0)} | {int(str(e.get("air_date") or "0")[:4] or 0) for e in eps}
            years.discard(0)
            tnorm = {parser.norm_title(target_title or "")}   # aliases may name a later season's anime: years decide
            # its own year settles it ('Kino no Tabi (2017)'), and so does the title of one of the show's seasons
            # ('Yamato yo Towa ni - Rebel 3199' is Star Blazers 2199 season 4)
            said = {int(y) for y in re.findall(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?![\dp])", rel)}
            if hits and years and any(abs(a - b) <= 1 for a in said for b in years):
                hits = []
            if hits and (not re.search(r"[a-z]{3}", nt) or (len(eps) == 1 and _carries_a_part(rel, eps[0].get("title"), target_title))):
                hits = []   # a Japanese name leaves only its number ('100'), and an episode's own title settles it
            if hits and any(set(nt.split()) <= set(parser.norm_title(n).split()) for n in [target_title] + list((target_ids or {}).get("alt_titles") or [])
                            + list(_anidb_titles((target_ids or {}).get("tvdb_id")) or []) if n):
                hits = [h for h in hits if parser.norm_title(h.get("title") or "") == nt]   # 'Yamato' is short for this show, and only a nickname of the other
            if hits and (target_ids or {}).get("tvdb_id"):
                from . import hunter as _h
                ser = next((x for x in clients.sonarr_series_list() if int(x.get("tvdbId") or 0) == int(target_ids["tvdb_id"])), None)
                flat = f" {parser.norm_title(re.sub(r'[._]', ' ', rel))} "
                if ser and (_h._own_title_season(rel, ser) in {int(e.get("season") or 0) for e in eps}
                            or any(n in {int(e.get("season") or 0) for e in eps} and f" {t} " in flat for t, n in _h._season_titles(ser).items())):
                    hits = []
                elif ser and any(re.sub(r"\W", "", str(a.get("title") or "").lower()) == nt.replace(" ", "") and a.get("sceneSeasonNumber") in (None, -1) and a.get("seasonNumber") in (None, -1)
                                 for a in [{"title": ser.get("title")}] + list(ser.get("alternateTitles") or [])):
                    hits = []       # a name of the whole show: 'Dragon Ball Z Kai', 'Kiss x Sis' for KissXSis
                elif ser and ser.get("id"):
                    # a season runs for years: 'Pokemon Horizons' (2023) is still right for its 2026 episodes
                    sns = {int(e.get("season") or 0) for e in eps}
                    years |= {int(str(e.get("airDate"))[:4]) for e in config.ttl_cached(
                        f"sonarr_eps:{int(ser['id'])}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ser['id'])}", timeout=60) or [])
                        if int(e.get("seasonNumber") or 0) in sns and str(e.get("airDate") or "")[:4].isdigit()}
            n_rel = parsed.get("episode") if parsed.get("season") is None else None
            if hits and n_rel:
                hits = [h for h in hits if not h.get("episodes") or int(h["episodes"]) >= int(n_rel) or (h.get("type") == "TV" and int(n_rel) <= 3 * int(h["episodes"]))]
                # 'Grappler Baki - Episode 25' is not the OVA of 1994; a TV show counts on into its next season
            if hits and len(nt) >= 8 and any(abs(len(a) - len(b)) <= 1 and (a.startswith(b) or b.startswith(a)) for a in [nt.replace(" ", "")]
                                             for b in [re.sub(r"\W", "", parser.norm_title(target_title or ""))]):
                hits = []       # 'Anime-Gatari' for Anime-Gataris
            if hits and years and nt not in tnorm and not any(abs(int(h["year"]) - y) <= 1 for h in hits for y in years):
                blatant.append(f"Release is named for another anime: '{hits[0]['title']}' ({hits[0]['year']}), not "
                               f"{target_title} episodes from {min(years)}")
        except Exception:
            pass

    # 2. Extra / Junk / OVA keywords on non-batch grabs
    if not is_batch:
        mj = parser._RE_SOURCE_JUNK.search(rel)
        if mj and not parser._RE_SOURCE_JUNK.search(title_ctx):
            if arr_type == "radarr":
                blatant.append(f"Release contains '{mj.group(1)}' (extra/promo grabbed as main movie)")
            elif eps and (eps[0].get("season") or 0) > 0:
                blatant.append(f"Release contains '{mj.group(1)}' (extra/promo grabbed for regular S{int(eps[0].get('season') or 0):02d}E{int(eps[0].get('episode') or 0):02d})")
        mo = parser._RE_SOURCE_OVA.search(rel)
        if mo and not parser._RE_SOURCE_OVA.search(title_ctx):
            if arr_type == "sonarr" and eps and (eps[0].get("season") or 0) > 0 and not _is_an_ova_series(target_title):
                warns.append(f"Release contains '{mo.group(1)}' (special/OVA grabbed for regular S{int(eps[0].get('season') or 0):02d}E{int(eps[0].get('episode') or 0):02d})")

    # 2b. A special that shares the show's own name (Gantz S00E02 'Gantz', the 2011 live-action film): a release named
    # just the show ('[RH] Gantz [DVDRip]') is the show itself unless it names the special's own year
    if arr_type == "sonarr" and len(eps) == 1 and int(eps[0].get("season") or 0) == 0 and not parser._RE_SE.search(rel):
        e_t = parser.norm_title(eps[0].get("title") or "")
        e_d = parser.parse_date(eps[0].get("air_date"))
        film_cut = bool(re.search(r"(?i)\b(?:movie|film|gekijou?ban|theatrical)\b", rel))
        if e_t and e_t == parser.norm_title(target_title or "") and e_d and not film_cut:
            yrs = {int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", rel)}
            if e_d.year not in yrs:
                blatant.append(f"The special S00E{int(eps[0].get('episode') or 0):02d} has the show's own name '{eps[0].get('title')}'; "
                               f"this release doesn't name its year ({e_d.year}), so it is the show, not the special")

    # 3. Future / Impossible fresh Blu-ray check
    # a file already downloaded was released: a future TVDB date is TVDB's error (Welsh & Shedar S01E12, an early
    # Amazon drop dated 2027-01-14), not a sign of the wrong file
    if arr_type == "sonarr" and eps and not already_out:
        dts = [parser.parse_date(e.get("air_date")) for e in eps]
        known_dts = [d for d in dts if d is not None]
        if known_dts and all(d > today for d in known_dts):
            days_ahead = min((d - today).days for d in known_dts)
            if days_ahead > 30 or (is_bd and days_ahead > 14):
                blatant.append(f"Target episode(s) don't air for {days_ahead} days ({min(known_dts).isoformat()}) — impossible {'Blu-ray ' if is_bd else ''}grab")
            elif days_ahead > 7:
                warns.append(f"Target episode(s) air {days_ahead} days in the future ({min(known_dts).isoformat()})")
        elif is_bd and known_dts and all((e.get("season") or 0) > 0 for e in eps):
            days_since = (today - max(known_dts)).days
            if days_since < 45:
                blatant.append(f"Blu-ray grabbed only {days_since}d after TV broadcast ({max(known_dts).isoformat()}) — impossible for newly aired TV anime (likely old-season mislabel)")
        elif not known_dts and all(parser.norm_title(e.get("title")) in ("", "tba", "tbd", "to be announced") for e in eps):
            if is_bd:
                blatant.append("Blu-ray release grabbed for undated TBA episode")
            else:
                warns.append("Release grabbed for undated TBA episode")
    elif arr_type == "radarr" and movie_meta:
        m_yr = movie_meta.get("year")
        if m_yr and int(m_yr) > today.year + 1:
            blatant.append(f"Movie release year is {m_yr} (far future)")
        else:
            dig = parser.parse_date(movie_meta.get("digitalRelease"))
            phy = parser.parse_date(movie_meta.get("physicalRelease"))
            earliest_home = min([d for d in (dig, phy) if d], default=None)
            if is_bd and earliest_home and (earliest_home - today).days > 45:
                blatant.append(f"Blu-ray grabbed {(earliest_home - today).days}d before home release ({earliest_home.isoformat()})")

    # 4. Single-episode SxxEyy contradiction
    if arr_type == "sonarr" and len(eps) == 1 and not is_batch:
        aep = eps[0]
        s_arr, e_arr, abs_arr = aep.get("season"), aep.get("episode"), aep.get("absolute")
        s_rel, e_rel = parsed["season"], parsed["episode"]
        # the release names the episode itself: 'Pokemon - 035 - The Bridge Bike Gang' is it, though TVDB counts it as 36
        if e_rel is not None and e_arr is not None and not _carries_title(rel, aep.get("title"), target_title or ""):
            if s_rel is not None and s_arr is not None:
                if s_rel == s_arr and e_rel != e_arr and e_rel != abs_arr and not (s_rel == 0 and e_rel == 0) and not (s_rel == 0 and _names_special(rel, aep.get("title"))):
                    blatant.append(f"Release says S{s_rel:02d}E{e_rel:02d} but Sonarr matched S{s_arr:02d}E{e_arr:02d}")
                elif (s_rel == 0 or s_arr == 0) and s_rel != s_arr and e_rel != 0:   # 'S01E00' is no episode number
                    # Sonarr's own scene mapping says the release's SxxEyy is this slot (TVDB moved Trigun Stampede E12
                    # 'High Noon at July' to S00E01): no contradiction
                    if not (aep.get("scene_season") == s_rel and aep.get("scene_episode") == e_rel):
                        warns.append(f"Release S{s_rel:02d}E{e_rel:02d} vs Sonarr S{s_arr:02d}E{e_arr:02d} (Specials/Season mismatch)")
            elif s_rel is None and s_arr is not None and s_arr > 0:
                cour_reset = bool(re.search(r"\b(part|cour|season|s)\s*[2-9]\b|2nd|3rd|4th", rel, re.I))
                if e_rel not in (e_arr, abs_arr) and not cour_reset and (abs_arr is None or e_arr == abs_arr or e_rel > abs_arr):
                    # a show counted from 1 has one numbering: 'El Hazard The Wanderers Ep15' is not its episode 8. One off can be a
                    # recap someone counted, so that stays a question
                    far = _named_just_so(parsed["title"], [target_title]) and s_arr == 1 and e_arr == abs_arr and abs(e_rel - e_arr) >= 3 and re.search(rf"(?i)(?:\bep(?:isode)?\.?\s*|_ep|\s-\s)0*{e_rel}(?:v\d)?(?![0-9.])", rel)
                    (blatant if far else warns).append(f"Release ep #{e_rel} disagrees with Sonarr S{s_arr:02d}E{e_arr:02d} (abs={abs_arr})")

    if arr_type == "sonarr" and eps:
        try:
            says = _season_it_says(rel, eps, parsed, target_ids) or _other_by_its_name(rel, eps, target_ids, clients.sonarr_series_list(), _regular_episodes(target_ids))
            if says:
                blatant.append(says)
        except Exception as sx:
            print(f"[WARN] Season by name check failed: {sx}")

    # 4b. The release names another show (Sonarr grabbed or imported the wrong series and renamed it)
    if arr_type == "sonarr":
        try:
            lib = _sonarr_title_library()
            tgt = lib.get(target_title or "") or {"title": target_title, "alt_titles": []}
            tgt = {"title": tgt["title"], "tvdb_id": tgt.get("tvdb_id") or (target_ids or {}).get("tvdb_id"),
                   "alt_titles": list(tgt["alt_titles"]) + list((target_ids or {}).get("alt_titles") or [])}
            sev_t, why_t = release_names_other_show(rel, tgt, list(lib.values()), episodes=eps)
            if sev_t == "blatant":
                blatant.append(why_t)
            elif sev_t == "warn":
                warns.append(why_t)
        except Exception as tx:
            print(f"[WARN] Release title check failed: {tx}")

    # 5. Year contradiction
    rel_yr = parser.extract_source_year(rel)
    if rel_yr and arr_type == "radarr" and re.search(r"\(\d{4}\)\s*-\s*S\d{1,2}E\d{1,4}\b", rel):
        rel_yr = None   # a Sonarr library name ('Lupin III (1971) - S00E47 - ...'): that year is the series', not the film's
    if rel_yr:
        if arr_type == "radarr" and target_year:
            diff = min(abs(rel_yr - y) for y in movie_years(movie_meta) | {int(target_year)})
            if diff > 1 and (movie_meta or {}).get("id"):
                try:   # Radarr's webhook sends the film without its release dates
                    full = http_pool.arr_req("radarr", "GET", f"/api/v3/movie/{int(movie_meta['id'])}", timeout=15) or {}
                    diff = min(abs(rel_yr - y) for y in movie_years(full) | {int(target_year)})
                except Exception:
                    pass
            if diff > 2:
                blatant.append(f"Release year ({rel_yr}) conflicts with Radarr movie year ({target_year})")
            elif diff > 1 and not _year_of_the_film(target_title, rel_yr):
                warns.append(f"Release year ({rel_yr}) differs from Radarr movie year ({target_year})")
        elif arr_type == "sonarr" and eps:   # whole packs too: 'Hunter x Hunter 2011 - S03' was queued for the 1999 S03
            ep_dt = parser.parse_date(eps[0].get("air_date")) if len(eps) == 1 else None
            ser_yr = int(target_year) if target_year else None
            try:
                other = _year_of_other_show(rel, target_title, rel_yr, ser_yr) or _remake_meant(rel, rel_yr, (target_ids or {}).get("tvdb_id"), clients.sonarr_series_list())
            except Exception as yx:
                print(f"[WARN] Same-name check failed: {yx}")
                other = None
            own_yrs = _season_years(target_ids, eps) if re.search(rf"[a-z!?)]\s{rel_yr}\s+-\s+\d{{1,3}}(?:v\d)?\s", rel, re.I) and int(eps[0].get("season") or 0) else None
            later = next((n for n, ys in sorted(_season_years(target_ids, eps, others=True).items()) if rel_yr in ys), None) if own_yrs and rel_yr not in own_yrs else None
            if later and not other:   # 'Berserk 2017 - 02' is season 2 of the 2016 show
                blatant.append(f"The release is made for season {later} ({rel_yr}), not season {int(eps[0]['season'])}")
            elif other:
                blatant.append(f"Release is the show of the same name from {other}, which you have too, not the {ser_yr} one")
            elif ep_dt:
                if ep_dt > today + datetime.timedelta(days=14) and rel_yr <= today.year:
                    blatant.append(f"Release year ({rel_yr}) conflicts with future Sonarr air date ({ep_dt.isoformat()})")
                elif abs(rel_yr - ep_dt.year) > 1 and (not ser_yr or abs(rel_yr - ser_yr) > 1) and str(rel_yr) not in str(eps[0].get("title") or "") \
                        and rel_yr not in _season_years(target_ids, eps):   # 'More Otaku no Video 1985'; 'Pocket Monsters (2023) 160' of 2026
                    meant = _made_for_season(rel_yr, _season_years(target_ids, eps), _season_years(target_ids, eps, others=True)) \
                        if int(eps[0].get("season") or 0) and re.search(rf"\({rel_yr}\)", rel) else None
                    if meant:
                        blatant.append(f"The release is made for season {meant} ({rel_yr}), not season {int(eps[0]['season'])}")
                    else:
                        warns.append(f"Release year ({rel_yr}) conflicts with Sonarr air year ({ep_dt.year})")

    # 5b. Grabbed for a special, named for a film you have: 'My Hero Academia World Heroes Mission' for S00E01 came back from
    # another indexer the minute the first copy was removed
    if (arr_type == "sonarr" and not blatant and len(eps) == 1 and int(eps[0].get("season") or 0) == 0 and not _carries_a_part(rel, eps[0].get("title"), target_title)):
        try:
            t = _is_another_you_have(rel, None, target_title or "", eps[0].get("title") or "", _your_films())
            shared = (_title_tokens(eps[0].get("title") or "") & _title_tokens(t or "")) - _title_tokens(target_title or "")
            if t and not (shared and (parsed["season"], parsed["episode"]) == (0, eps[0].get("episode"))):   # 'S00E05 Endless Waltz 01' is the OVA, not the film
                blatant.append(f"Release is the film '{t}', which you already have, not '{eps[0].get('title')}'")
        except Exception as fx:
            print(f"[WARN] Film-name check failed: {fx}")

    # 6. No year, but the episode title is the other show's ('Berserk.S01E02.The.Band.of.the.Hawk' for Berserk (2016))
    if arr_type == "sonarr" and not blatant and len(eps) == 1 and not is_batch:
        try:
            oth = _title_of_same_named(rel, target_title, eps[0])
            if oth:
                blatant.append(oth)
        except Exception as nx:
            print(f"[WARN] Same-name episode check failed: {nx}")

    if blatant:
        return "blatant", "; ".join(blatant + warns)
    if warns:
        return "warn", "; ".join(warns)
    return "", ""


def validate_arr_source(arr_hint, filename, mi=None):
    """Post-import sanity check on unrecognized files using pre-import name, torrent name, MediaInfo runtime & dual-audio."""
    if not arr_hint or arr_hint.get("arr") == "path_tags":
        return ""
    orig = arr_hint.get("original_file_path") or ""
    scene = arr_hint.get("scene_name") or ""
    torrent = arr_hint.get("torrent_name") or ""
    orig_base = os.path.basename(orig.replace("\\", "/")) if orig else ""
    reasons = []
    arr_type = "radarr" if arr_hint.get("media_type") == "movie" else "sonarr"

    probe = orig_base or scene or torrent
    if probe:
        _, rsn = evaluate_grab_rules(
            arr_type, probe, arr_hint.get("title") or "",
            target_year=arr_hint.get("year"),
            target_ids={"tvdb_id": arr_hint.get("tvdb_id"), "tmdb_id": arr_hint.get("tmdb_id"), "imdb_id": arr_hint.get("imdb_id"), "alt_titles": arr_hint.get("alt_titles") or []},
            episodes=arr_hint.get("episodes") or [],
            already_out=True,
        )
        if rsn:
            reasons.append(rsn)

    if torrent and torrent != probe:
        src_ids = parser.extract_path_ids(torrent)
        for k in ("tvdb_id", "tmdb_id", "imdb_id"):
            if src_ids.get(k) and arr_hint.get(k) and str(src_ids[k]).lower() != str(arr_hint[k]).lower():
                reasons.append(f"Torrent tag {k}={src_ids[k]} conflicts with Arr {k}={arr_hint[k]}")

    # Runtime check
    dur_min = (mi or {}).get("duration_min")
    listed = float(arr_hint.get("runtime") or 0)
    if isinstance(dur_min, (int, float)) and dur_min > 0 and listed:
        if arr_type == "radarr" and listed >= 40 and abs(dur_min - listed) <= max(2.0, 0.03 * listed):
            # the year of a new edition ('Laputa.Castle.in.the.Sky.2014...'), and the length to the minute
            reasons = [r for r in reasons if not re.match(r"Release year \(\d+\) (?:conflicts with|differs from) Radarr[^;]*$", r)]
        if arr_type == "sonarr" and dur_min >= 1.6 * listed:
            # 'Burn the Witch' of 60 minutes is no 20-minute episode of the show, whatever its name leaves out
            reasons = [r for r in reasons if not ("has the show's own name" in r and r.count(";") <= 1)]
    if isinstance(dur_min, (int, float)) and 0 < dur_min < 4.0 and not 0 < listed <= 6:
        if arr_type == "radarr":
            reasons.append(f"Duration is only {dur_min}m for a Radarr movie (likely trailer/extra)")
        else:
            eps = arr_hint.get("episodes") or []
            if eps and (eps[0].get("season") or 0) > 0 and not parser._RE_SOURCE_JUNK.search(eps[0].get("title") or ""):
                reasons.append(f"Duration is only {dur_min}m for regular Sonarr S{int(eps[0].get('season') or 0):02d}E{int(eps[0].get('episode') or 0):02d}")

    # Dual-audio tag vs actual audio track count regression
    acnt = (mi or {}).get("audio_count")
    if isinstance(acnt, int) and acnt == 1 and parser._RE_DUAL_AUDIO.search(f"{filename} {orig_base} {torrent}"):
        reasons.append(f"Dual-Audio regression: filename/release claims Dual-Audio but MediaInfo only found 1 audio stream ({(mi or {}).get('audio_langs')})")

    return "; ".join(reasons)


def upsert_arr_audit(audit_key, stage, arr_type, severity, title, target_label, actual_label, reason, queue_id=None, download_id="", arr_file_id=None, shoko_file_id=None):
    with db.db_conn() as c:
        row = c.execute("SELECT status FROM arr_audits WHERE audit_key=?", (audit_key,)).fetchone()
        if row and row["status"] in ("dismissed", "blocklisted", "deleted", "alt_order", "remapped", "rescued"):
            # A queued grab the AI waved through as 'alternate order' comes back when a fixed rule now proves it wrong
            # (Fist of the Blue Sky: 'Regenesis 2nd Season' grabs for the 2006 S01, dismissed by the planner)
            if not (row["status"] == "alt_order" and stage == "pre_rename" and severity == "blatant"):
                return False
        c.execute("""
        INSERT INTO arr_audits (audit_key, stage, arr_type, severity, title, target_label, actual_label, reason, queue_id, download_id, arr_file_id, shoko_file_id, status, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', CURRENT_TIMESTAMP)
        ON CONFLICT(audit_key) DO UPDATE SET
          severity=excluded.severity, title=excluded.title, target_label=excluded.target_label,
          actual_label=excluded.actual_label, reason=excluded.reason,
          queue_id=COALESCE(excluded.queue_id, arr_audits.queue_id),
          download_id=COALESCE(NULLIF(excluded.download_id,''), arr_audits.download_id),
          arr_file_id=COALESCE(excluded.arr_file_id, arr_audits.arr_file_id),
          shoko_file_id=COALESCE(excluded.shoko_file_id, arr_audits.shoko_file_id),
          updated_at=CURRENT_TIMESTAMP
        """, (audit_key, stage, arr_type, severity, title, target_label, actual_label, reason, queue_id, download_id or "", arr_file_id, shoko_file_id))
    return True


def find_queue_item_id(arr_type, download_id="", release_title=""):
    try:
        q = http_pool.arr_req(arr_type, "GET", "/api/v3/queue?pageSize=2000", timeout=30)
        recs = q.get("records", []) if isinstance(q, dict) else (q or [])
        dl_l, rt_l = (download_id or "").lower(), (release_title or "").lower()
        for r in recs:
            if dl_l and str(r.get("downloadId") or "").lower() == dl_l:
                return int(r["id"])
        for r in recs:
            if rt_l and str(r.get("title") or "").lower() == rt_l:
                return int(r["id"])
    except Exception as e:
        print(f"[WARN] Queue lookup failed ({arr_type}): {e}")
    return None


def _tvdb_folded(shoko_ep, shoko_series_name, arr_hint):
    """TVDB often files a franchise's sequels as later seasons of one show (Saint Seiya S9-S10 = Saint Seiya Omega,
    Star Blazers 2199 S4 = Rebel 3199), while AniDB/TMDB keep them apart: a different TMDB show is then expected, not
    a wrong file. It is that case when the Sonarr slot aired the same day as Shoko's episode with the same number, or
    the slot's own title carries the sequel's name ('Omega: ...'). -> bool"""
    aep = (arr_hint.get("episodes") or [{}])[0]
    if not shoko_ep or not aep:
        return False
    s_dt, a_dt = parser.parse_date(shoko_ep.get("air_date")), parser.parse_date(aep.get("air_date"))
    same_no = shoko_ep.get("number") is not None and int(shoko_ep.get("number") or -1) in (int(aep.get("episode") or -2), int(aep.get("absolute") or -2))
    if s_dt and a_dt and abs((s_dt - a_dt).days) <= 2 and (same_no or parser.titles_genuinely_match(shoko_ep.get("title"), aep.get("title"))):
        return True
    own = {w for w in parser.norm_title(shoko_series_name or "").split() if len(w) >= 4}
    show = {w for w in parser.norm_title(arr_hint.get("title") or "").split()}
    extra = own - show
    return bool(extra) and extra <= set(parser.norm_title(aep.get("title") or "").split())


def _year_of_the_film(title, year):
    """The offline anime database dates a film of this very name to that year ('Neo Tokyo': 1987, TMDB says 1989). -> bool"""
    try:
        from . import animedb
        return any(h.get("year") and int(h["year"]) == int(year) for h in animedb.lookup_title(parser.norm_title(title or ""), limit=12))
    except Exception:
        return False


def _minutes(run):
    """'2:00:29' or '24:16' -> minutes"""
    p = [int(x) for x in re.findall(r"\d+", str(run or ""))]
    return (p[0] * 60 + p[1] + p[2] / 60 if len(p) == 3 else p[0] + p[1] / 60 if len(p) == 2 else 0.0)


def _is_another_you_have(name, minutes, show, slot_title, others):
    """A download for a special whose own name is another film or special you have, of the same length to the minute: 'A
    wakening of the Trailblazer' for Gundam 00's recap, 'Afro Samurai Resurrection' for S00E01. others: [(title, minutes)]
    minutes None: a release not downloaded yet, by its name alone. -> title or None"""
    words, base = _title_tokens(re.sub(r"[._]", " ", name or "")), _title_tokens(show)
    # "The Movie (Director's Cut)" names no work of its own: 'Afro Samurai Resurrection Director's Cut' came back three times for it
    mine = _title_tokens(slot_title) - base - {"movie", "film", "director", "directors", "cut", "extended", "edition", "version", "special", "complete"}
    if minutes == 0 or (mine and mine <= words):
        return None
    for t, m, *_ in others:
        own = _title_tokens(t) - base - {"movie", "film"}
        if m and (minutes is None or abs(m - minutes) <= 1) and own and max(map(len, own)) >= 6 and own <= words:
            if len(own) == 1:   # one common word is no title: 'Air in Summer - Universe' was refused as the film 'The Summer'
                said = {w for w in _title_tokens(parser.parse_anime_filename(name or "").get("title") or "") if not re.search(r"\d", w)} - base - {"movie", "film", "the", "director", "directors", "cut", "extended", "edition", "version", "special", "complete"}
                if said != own:
                    continue
            return t
    return None


def _disc(f):
    """Sonarr's or Radarr's record of a file says it is from a Blu-ray. -> bool"""
    return "bluray" in str((((f or {}).get("quality") or {}).get("quality") or {}).get("source") or "").lower()


def _better_copy(size, disc, kept):
    """A second copy of something you have is worth a question only when it may be the better one: clearly bigger, and not a web
    copy beside a Blu-ray ('Afro Samurai: Resurrection'). kept: [(size, disc)] -> bool"""
    return max(k[0] for k in kept) < 0.9 * size and (disc or not any(k[1] for k in kept))


def _your_films():
    """Films with a file in Radarr. -> [(title, minutes, size, is it a Blu-ray)]"""
    return config.ttl_cached("radarr_films_owned", 600, lambda: [
        (m.get("title") or "", _minutes(((m.get("movieFile") or {}).get("mediaInfo") or {}).get("runTime")), int((m.get("movieFile") or {}).get("size") or 0), _disc(m.get("movieFile")))
        for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=90) or [] if m.get("hasFile")] if config.ANIME_RADARR_URL else [])


def names_its_slot(release, slot, episodes):
    """The release carries the whole title of the special it stands in, and no longer title of another special: 'Eureka Seven Ao -
    Final Episode One More Time' is S00E22 'Final Episode: One More Time', not S00E15 '... - Lord Don't Slow Me Down Part-A',
    whatever date the hash gives. It was moved there, S00E22 was empty again and the same file came back. -> bool"""
    if int((slot or {}).get("season") or 0) != 0:
        return False
    flat, t = f" {parser.norm_title(re.sub(r'[._]', ' ', release or ''))} ", parser.norm_title((slot or {}).get("title") or "")
    if len(t.split()) < 3 or len(t) < 12 or f" {t} " not in flat:
        return False
    return not any(len(o) > len(t) and f" {o} " in flat for o in (parser.norm_title(e.get("title") or "") for e in episodes or [] if int(e.get("seasonNumber") or 0) == 0))


def names_regular_episode(name, special_title, episodes):
    """The file says S01E10 and, behind it, the title this show's S01E10 has ('Pandora ... Ghost Urn S01E10 Fear'). The number
    alone proves nothing: Crunchyroll and others post specials as S01E00, S01E13 or 'Reawakened S01E04'. -> (season, episode) or None"""
    stem = re.sub(r"\.(?:mkv|mp4|avi)$", "", str(name or ""), flags=re.I)
    m = re.search(r"(?<![A-Za-z0-9])S(0[1-9]|[1-9]\d?)[\s._]?E(\d{1,3})(?!\d)(.*)$", stem, re.I)
    if not m:
        # 'Kuroko's Basketball - Episode 43 - Like I'd Lose': the number through the whole show and that episode's title
        # (TheTVDB counts the special 'Episode 41.5' as 43 too, so Sonarr put it there)
        flat, own = f" {parser.norm_title(re.sub(r'[._]', ' ', stem))} ", parser.norm_title(special_title or "")
        hits = []
        for e in episodes or []:
            t = parser.norm_title(e.get("title") or "")
            if int(e.get("seasonNumber") or 0) > 0 and len(t) >= 8 and len(t.split()) >= 2 and not re.match(r"(?:episode|part) \d", t) and t not in own and f" {t} " in flat:
                before = flat[:flat.index(f" {t} ")].split()
                if before and before[-1].isdigit() and int(before[-1]) in (int(e.get("absoluteEpisodeNumber") or -1), int(e.get("episodeNumber") or -1)):
                    hits.append((int(e["seasonNumber"]), int(e["episodeNumber"])))
        return hits[0] if len(set(hits)) == 1 else None
    sn, no, rest = int(m.group(1)), int(m.group(2)), f" {parser.norm_title(re.sub(r'[._]', ' ', m.group(3)))} "
    t = next((parser.norm_title(e.get("title") or "") for e in episodes or [] if int(e.get("seasonNumber") or 0) == sn and int(e.get("episodeNumber") or 0) == no), "")
    if len(t) < 4 or t in ("tba", "tbd") or re.match(r"(?:episode|part) \d", t) or t in parser.norm_title(special_title or "") or f" {t} " not in rest:
        return None
    return sn, no


def close_one_file_seasons():
    """A season of shorts released as one file: '[ASW] Youjo Shachou - S01E01' runs 28 minutes and is all 13 three-minute episodes.
    Sonarr calls twelve missing and they were searched on every run. When Shoko has every episode of that season from that one
    file, the rest are taken off the search. -> episodes taken off"""
    off = 0
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        rt = int(s.get("runtime") or 0)
        for sn in s.get("seasons") or []:
            st = sn.get("statistics") or {}
            total, num = int(st.get("totalEpisodeCount") or 0), int(sn.get("seasonNumber") or 0)
            if num <= 0 or not sn.get("monitored") or not 0 < rt <= 10 or int(st.get("episodeFileCount") or 0) != 1 or total < 4:
                continue
            try:
                eps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=60) or [] if int(e["seasonNumber"]) == num]
                files = [f for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(s['id'])}", timeout=60) or [] if int(f.get("seasonNumber") or 0) == num]
                if len(files) != 1 or _minutes((files[0].get("mediaInfo") or {}).get("runTime")) < 0.6 * rt * total:
                    continue
                name = os.path.basename(str(files[0].get("path") or ""))
                hit = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith?path={urllib.parse.quote(name)}&include=XRefs", timeout=30) or []
                have = {x.get("AniDB") for f in hit for y in f.get("SeriesIDs") or [] for x in y.get("EpisodeIDs") or []}
                if len(have) < total:
                    continue
                ids = [int(e["id"]) for e in eps if not e.get("hasFile") and e.get("monitored")]
                if ids:
                    arrs.monitor(ids, False)
                    off += len(ids)
                    print(f"[GUARD] {s.get('title')} S{num:02d}: one file holds all {total} episodes; {len(ids)} no longer searched")
            except Exception as ex:
                print(f"[WARN] One-file season {s.get('title')}: {str(ex)[:120]}")
    return off


def remove_proven_copies():
    """A downloaded file that AniDB's hash says is another episode of the show, which has its own file: Ajin's film 'Shougeki'
    held a second 'Satou: Zero'. The planner's AI gave it 88% and it stayed. Hash plus both files are proof enough. -> removed"""
    done = 0
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM arr_audits WHERE status='open' AND stage='post_hash' AND arr_type='sonarr' AND severity='blatant' "
                                           "AND reason LIKE 'Wrong Duplicate Episode! Valid copy already exists at %'")]
    for r in rows:
        fid = int(r.get("arr_file_id") or 0)
        m = re.match(r"Wrong Duplicate Episode! Valid copy already exists at S(\d+)E(\d+)", r["reason"] or "")
        if not fid or not m or not _hunter_grabbed(r) or users_own_file("sonarr", fid):
            continue
        try:
            f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=30) or {}
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(f['seriesId'])}", timeout=60) or []
        except Exception:
            continue
        other = next((e for e in eps if (int(e["seasonNumber"]), int(e["episodeNumber"])) == (int(m.group(1)), int(m.group(2)))), {})
        here = [e for e in eps if int(e.get("episodeFileId") or 0) == fid]
        if not other.get("hasFile") or int(other.get("episodeFileId") or 0) in (0, fid) or len(here) != 1:
            continue
        try:
            delete_arr_bad_file("sonarr", fid, audit_key=r["audit_key"])
            done += 1
            print(f"[GUARD] Removed {r['title']} {r['target_label']}: it is S{int(m.group(1)):02d}E{int(m.group(2)):02d} by its hash, which has its own file")
        except Exception as ex:
            print(f"[WARN] Proven copy #{fid} not removed: {str(ex)[:140]}")
    return done


def film_for_short_special(release, slot_title, listed, minutes=None):
    """A film where a short special belongs: '[Techmod] Ajin Movies 1-3' was sent for the 25-minute OVA 'The Shinya Nakamura
    Incident', and its first film (107 minutes) stood there. minutes None: judged by the name alone, before the grab. -> bool"""
    film = r"\b(?:movies?|films?|gekijou?ban)\b"
    if not 0 < int(listed or 0) <= 60 or re.search(film, slot_title or "", re.I) or not re.search(film, re.sub(r"[._]", " ", release or ""), re.I):
        return False
    words = {w for w in _title_tokens(slot_title or "") if len(w) >= 5}
    if words and words <= _title_tokens(re.sub(r"[._]", " ", release or "")):
        return False   # it names the special too: 'Movie + The Shinya Nakamura Incident'
    return minutes is None or (minutes >= 60 and minutes >= 2.5 * listed)


def _no_episode_reason(minutes, languages, listed, release, show, regular=None, slot_title=""):
    """A downloaded special that can't be one: a PC game, or a film three times as long as listed, without Japanese and
    without the show's name in its release (a BBC stage play for a 25-minute OVA), or a regular episode by number and
    title. -> reason or ''"""
    from . import hunter
    if hunter._RE_GAME.search(str(release or "").strip()):
        return "it is a game"
    if 0 < minutes <= 3 and listed >= 10 and re.search(r"(?<![a-z])sample(?![a-z])", str(release or ""), re.I):
        return f"a sample of {minutes:.0f} minute(s)"
    if 0 < listed <= 10 and minutes >= 60:
        return f"{int(minutes)} minutes, the special is a short of {int(listed)}"
    half = re.search(r"\bepisode (\d+)[.,]5\b", str(slot_title or ""), re.I)   # 'Episode 41.5' is not 'Episode 43 - Like I'd Lose'
    says = re.search(r"\b(?:episode|ep)[ ._]*0*(\d{1,3})(?![\d.,]*[.,]5)\b", re.sub(r"_", " ", str(release or "")), re.I)
    if half and says and not re.search(rf"\b0*{half.group(1)}[.,]5\b", str(release or "")):
        return f"it says episode {int(says.group(1))}, the special is episode {half.group(1)}.5"
    langs = {x for x in re.split(r"[^a-z]+", str(languages or "").lower()) if x}
    words, own = _title_tokens(re.sub(r"[._]", " ", str(release or ""))), _title_tokens(show)
    if minutes >= 90 and listed >= 10 and minutes >= 3 * listed and langs and not langs & {"jpn", "ja", "japanese"} and own and not own & words:
        return f"{int(minutes)} minutes without Japanese under another name, the special has {int(listed)}"
    if slot_title and film_for_short_special(release, slot_title, listed, minutes):
        return f"it is a film of {int(minutes)} minutes, the special has {int(listed)}"
    return f"it is season {regular[0]} episode {regular[1]} by number and title" if regular else ""


def _released_as():
    """The Hunter's own record of what it sent for each episode. -> {episode id: the release's own name}"""
    from . import arrs
    with db.db_conn() as c:
        try:
            return {int(r[0].rsplit(":", 1)[1]): arrs.sent_names(r[1]) for r in c.execute("SELECT item_key, pushed_title FROM hunt_log WHERE item_key LIKE 'sonarr:ep:%' AND pushed_title IS NOT NULL")}
        except Exception:
            return {}


def remove_no_specials(days=14):
    """Specials of the last two weeks that can't be what they were filed as (see _no_episode_reason). Downloads only. -> removed"""
    since, done = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"), 0
    sent = _released_as()
    hist = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/since?date={since}&eventType=downloadFolderImported&includeEpisode=true", timeout=90) or []
    for h in hist:
        fid, ep = str((h.get("data") or {}).get("fileId") or ""), h.get("episode") or {}
        if not fid.isdigit() or h.get("eventType") != "downloadFolderImported" or int(ep.get("seasonNumber") or 0) != 0 or int(ep.get("episodeFileId") or 0) != int(fid):
            continue
        dropped = os.path.basename(str((h.get("data") or {}).get("droppedPath") or ""))
        try:
            f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(fid)}", timeout=30) or {}
        except Exception:
            continue
        mi = f.get("mediaInfo") or {}
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(h['seriesId'])}", timeout=30) or {}
        # the clean name a release was sent under says nothing: 'Brynhildr in the Darkness - S00E01' was the BBC's play
        clean, original = sent.get(int(ep.get("id") or h.get("episodeId") or 0)) or ("", "")
        release = original if clean and parser.norm_title(clean) == parser.norm_title(h.get("sourceTitle") or "") else dropped or h.get("sourceTitle") or ""
        regular = names_regular_episode(dropped, ep.get("title"), config.ttl_cached(f"sonarr_eps:{int(h['seriesId'])}", 600, lambda: http_pool.arr_req(
            "sonarr", "GET", f"/api/v3/episode?seriesId={int(h['seriesId'])}", timeout=60) or []))
        why = _no_episode_reason(_minutes(mi.get("runTime")), mi.get("audioLanguages"), int(ep.get("runtime") or 0), release, ser.get("title") or "", regular, ep.get("title") or "")
        if not why or not downloaded_file("sonarr", int(fid)) or users_own_file("sonarr", int(fid)):
            continue
        key, lbl = f"nospecial:sonarr:{fid}", f"S00E{int(ep.get('episodeNumber') or 0):02d} - {ep.get('title')}"
        upsert_arr_audit(key, "post_hash", "sonarr", "blatant", ser.get("title") or "", lbl, dropped or h.get("sourceTitle") or "", f"Not this special: {why}", arr_file_id=int(fid))
        try:
            delete_arr_bad_file("sonarr", int(fid), audit_key=key)
            done += 1
            print(f"[GUARD] Removed {ser.get('title')} {lbl}: {why} ({dropped[:80]})")
        except Exception as ex:
            print(f"[WARN] Wrong special #{fid} not removed: {str(ex)[:140]}")
    return done


def remove_misnamed_specials(days=30):
    """Specials of the last month that are really a film in Radarr or another special of the show. Downloads only. -> removed"""
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    films, sent, done = None, {}, 0
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        if not any(x.get("seasonNumber") == 0 and (x.get("statistics") or {}).get("episodeFileCount") for x in s.get("seasons") or []):
            continue
        files = {int(f["id"]): f for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(s['id'])}", timeout=60) or [] if f.get("seasonNumber") == 0}
        fresh = {i for i, f in files.items() if str(f.get("dateAdded") or "") >= since}
        if not fresh:
            continue
        named = {}
        for h in http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={int(s['id'])}&seasonNumber=0", timeout=60) or []:
            fid = str((h.get("data") or {}).get("fileId") or "")
            if h.get("eventType") == "downloadFolderImported" and fid.isdigit():
                named[int(fid)] = h.get("sourceTitle") or ""
        if films is None:
            films, sent = _your_films(), _released_as()
        slots = {int(e["episodeFileId"]): e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}&seasonNumber=0", timeout=60) or [] if e.get("episodeFileId")}
        length = lambda i: _minutes((files[i].get("mediaInfo") or {}).get("runTime"))
        for fid in sorted(fresh & set(named) & set(slots)):
            e = slots[fid]
            clean, original = sent.get(int(e["id"])) or ("", "")
            if clean and original != clean and parser.norm_title(clean) == parser.norm_title(named[fid]):
                named[fid] = original   # sent under a clean name: 'Afro Samurai - S00E01' was 'Afro.Samurai.Resurrection.2009'
            # another special counts only when its own file was downloaded under its own title
            base = _title_tokens(s.get("title") or "")
            others = films + [(x.get("title") or "", length(i), int(files[i].get("size") or 0), _disc(files[i])) for i, x in slots.items() if i != fid and i in files
                              and _title_tokens(x.get("title") or "") - base <= _title_tokens(re.sub(r"[._]", " ", named.get(i) or ""))]
            t = _is_another_you_have(named[fid], length(fid), s.get("title") or "", e.get("title") or "", others)
            if not t or not downloaded_file("sonarr", fid) or users_own_file("sonarr", fid):
                continue
            kept = [(o[2], o[3]) for o in others if o[0] == t]
            key, lbl = f"misnamed:sonarr:{fid}", f"S00E{int(e['episodeNumber']):02d} - {e.get('title')}"
            upsert_arr_audit(key, "post_hash", "sonarr", "blatant", s.get("title") or "", lbl, named[fid], f"It is '{t}', which you already have, not '{e.get('title')}'", arr_file_id=fid)
            if _better_copy(int(files[fid].get("size") or 0), _disc(files[fid]), kept):
                continue   # this copy is the bigger one (a remux beside an encode): you choose, it stays on the list
            try:
                delete_arr_bad_file("sonarr", fid, audit_key=key)
                done += 1
                print(f"[GUARD] Removed {s.get('title')} {lbl}: it is '{t}' ({named[fid][:80]})")
            except Exception as ex:
                print(f"[WARN] Misnamed special #{fid} not removed: {str(ex)[:140]}")
    return done


def _year_of_other_show(rel, title, rel_yr, ser_yr, library=None):
    """The year in the release is the year of the other show with this name: 'Hunter x Hunter (2011) - S01E27' was
    grabbed 45 times for the 1999 series the day that was added, 100 GB already in the library. -> its year or None"""
    if not rel_yr or not ser_yr or abs(int(rel_yr) - int(ser_yr)) <= 1:
        return None
    base = lambda t: parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", t or ""))
    if library is None:
        library = config.ttl_cached("sonarr_name_years", 600, lambda: [(s.get("title") or "", int(s.get("year") or 0))
                                                                      for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []])
    want = base(title)
    # the year belongs to the name: right behind it, not an episode's date further on
    if not want or not parser.norm_title(rel).split(str(rel_yr))[0].strip().endswith(want):
        return None
    return next((y for t, y in library if y == int(rel_yr) and base(t) == want), None)


def _remake_meant(rel, rel_yr, tvdb, library):
    """The year is one the remake ran in, under any name the two share: 'Ranma ½ S02 (2025)' for the show of 1989, '[EMBER] Urusei
    Yatsura (2024) S02E17' for Those Obnoxious Aliens (1981). library: Sonarr's series. -> the other show's year or None"""
    mine = next((s for s in library if tvdb and int(s.get("tvdbId") or 0) == int(tvdb)), None)
    if not mine or not rel_yr:
        return None
    def ran(s):
        first = int(s.get("year") or 0)
        return first, max([first] + [int(str(s.get(k))[:4]) for k in ("lastAired", "previousAiring") if str(s.get(k) or "")[:4].isdigit()])
    a, b = ran(mine)
    if not a or a - 1 <= int(rel_yr) <= b + 1:
        return None
    before = re.sub(r"\s+s\d{1,2}(?:\s?e\d+)?$", "", parser.norm_title(re.sub(r"[._]", " ", rel)).split(str(rel_yr))[0].strip())
    # Sonarr knows it as 'Hell Teacher Nube', AniDB as 'Jigoku Sensei Nube': '[Erai-raws] Jigoku Sensei Nube (2025) - 04' is the remake
    every = _names_of(mine) | {n for n in (parser.norm_title(re.sub(r"\s*\(\d{4}\).*$", "", t or "")) for t in _anidb_titles(tvdb) or [] if isinstance(t, str)) if len(n) >= 4 and re.search("[a-z]{3}", n)}
    own = {n for n in every if before == n or before.endswith(" " + n)}
    for s in library:
        y, z = ran(s)
        if s is not mine and own & _names_of(s) and y and y <= int(rel_yr) <= z:
            return y
    ours = None
    for x in [x for n in own for x in animedb.lookup_title(n)]:     # a remake you don't have
        if x.get("type") in ("TV", "ONA") and abs(int(x.get("year") or 0) - int(rel_yr)) <= 1 and x.get("anidb_id"):
            ours = hunter_entries(mine) if ours is None else ours
            if int(x["anidb_id"]) not in ours:
                return int(x["year"])
    return None


def _same_named(title, library):
    """The other shows in the library with this name, year aside: 'Berserk' for 'Berserk (2016)'. -> [(title, id)]"""
    base = lambda t: parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", t or ""))
    want = base(title)
    return [(t, i) for t, i in library if want and t != title and base(t) == want]


def _sonarr_names():
    return config.ttl_cached("sonarr_names_ids", 600, lambda: [(s.get("title") or "", int(s["id"])) for s in
                                                               http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or [] if s.get("id")])


def _title_of_same_named(rel, title, ep, library=None, episodes_of=None):
    """A release without a year carries the title that the same-numbered episode has in ANOTHER show of this name, and no
    title of this show: 'Berserk.S01E02.The.Band.of.the.Hawk' (1997) became Berserk (2016) S01E02, 'Black.Jack.S01E01.
    The.Order.of.Operations' (2004) became the 1993 OVA. -> reason or ''"""
    if int(ep.get("season") or 0) <= 0:
        return ""
    library = _sonarr_names() if library is None else library
    others = _same_named(title, library)
    if not others:
        return ""
    if episodes_of is None:
        episodes_of = lambda i: config.ttl_cached(f"sonarr_eps:{i}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={i}", timeout=60) or [])
    p = parser.parse_anime_filename(rel or "")
    s, e = p.get("season"), p.get("episode")
    if e is None:
        return ""
    words = f" {parser.norm_title(rel)} "
    core = lambda t: re.sub(r"^(?:the|a|an) ", "", parser.norm_title(t or ""))
    show = core(re.sub(r"\s*\(\d{4}\)\s*$", "", title or ""))
    says = lambda t: len(core(t)) >= 8 and core(t) not in show and not re.match(r"(?:episode|part|tba|tbd)\b", core(t)) and f" {core(t)} " in words
    own = next((i for t, i in library if t == title), None)
    if says(ep.get("title")) or any(says(x.get("title")) for x in (episodes_of(own) if own else [])):
        return ""
    for t, i in others:
        for x in episodes_of(i):
            if int(x.get("seasonNumber") or 0) <= 0 or not says(x.get("title")) or parser.titles_genuinely_match(x.get("title") or "", ep.get("title") or ""):
                continue
            if x.get("episodeNumber") == e and s in (None, x.get("seasonNumber")) or (s is None and x.get("absoluteEpisodeNumber") == e):
                return f"Release is the show of the same name from '{t}': '{x.get('title')}' is its S{int(x['seasonNumber']):02d}E{int(x['episodeNumber']):02d}, not an episode of {title}"
    return ""


def _frame(path, at):
    """A tiny grey picture of one moment. -> bytes or None"""
    import subprocess
    p = subprocess.run(["ffmpeg", "-v", "error", "-threads", "2", "-ss", str(at), "-i", path, "-frames:v", "1", "-vf", "scale=32:18,format=gray", "-f", "rawvideo", "-"],
                       capture_output=True, timeout=120).stdout
    return p if len(p) == 576 else None


def _unlike(a, b):
    """How far apart two tiny pictures are, whatever their brightness. The same scene in two encodes: 1. Two scenes: 15-70"""
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    return sum(abs((x - ma) - (y - mb)) for x, y in zip(a, b)) / len(a)


def _flat(a):
    return sum(abs(x - sum(a) / len(a)) for x in a) / len(a) < 6   # black, white or a fade: equal to any other


def same_picture(a, b, seconds, frame=_frame):
    """Do two files of one length show the same thing? Ten moments, a few seconds of play. -> bool"""
    hits = seen = 0
    for i in range(1, 11):
        at = seconds * i / 11.0
        x = frame(a, at)
        if not x or _flat(x):
            continue
        seen += 1
        hits += any(y and _unlike(x, y) < 5 for y in (frame(b, max(0, at + o)) for o in (0, -0.5, 0.5, -1, 1, -2, 2, -3, 3)))
        if seen - hits > 1:
            return False   # two moments differ: no need to look on
    return seen >= 6 and hits >= 0.9 * seen


def _copy_of_special(release, title, minutes, slot, other_minutes, other_slot):
    """May the new file be another special of the show that is already there? Same length, that length fits the other's
    slot, and the release doesn't carry this special's own title. -> bool"""
    if not minutes or not other_minutes or minutes < 4 or abs(minutes - other_minutes) > 0.1 or not other_slot or abs(other_minutes - other_slot) > max(2, 0.25 * other_slot):
        return False
    want = _title_tokens(title)
    if want and want <= _title_tokens(re.sub(r"[._]", " ", release or "")):
        return False
    return not slot or abs(minutes - slot) > max(2, 0.25 * slot) or not want


def _shape(f):
    """Width by height of an episode file's picture, 1.33 or 1.78; 0 unknown"""
    m = re.match(r"(\d+)x(\d+)$", str(((f or {}).get("mediaInfo") or {}).get("resolution") or ""))
    return int(m[1]) / int(m[2]) if m and int(m[2]) else 0.0


def remake_suspects(files, first_year):
    """Files of an old 4:3 series that are widescreen and of another length than their neighbours: Saint Seiya (1986) S03
    held ten episodes of the 2024 CG remake, 23:00 each between originals of 23:28, 'Saint Seiya - S03E03 1080p CR WEB'.
    720x480 and 720x576 say nothing, a DVD stores either shape in them. A season that is widescreen as a whole (InuYasha's
    Final Act) is no suspect: at least three of its episodes must be 4:3. -> [file]"""
    if not first_year or first_year > 2002:
        return []
    reg = [f for f in files if int(f.get("seasonNumber") or 0) > 0 and _shape(f)]
    wide = [f for f in reg if _shape(f) >= 1.7]
    old = [f for f in reg if _shape(f) <= 1.46 and not re.match(r"7[02][04]x(?:480|576)$", str(f["mediaInfo"].get("resolution")))]
    if len(old) < 8:
        return []
    out = []
    for f in wide:
        near = sorted(_minutes(x["mediaInfo"].get("runTime")) for x in old if x["seasonNumber"] == f["seasonNumber"])
        if len(near) >= 3 and abs(_minutes(f["mediaInfo"].get("runTime")) - near[len(near) // 2]) * 60 >= 15:
            out.append(f)
    return out


def _fills_the_width(path, seconds, frame=None):
    """No black bars left and right: a 4:3 picture inside a 16:9 file is still the original. -> bool or None"""
    lit = seen = 0
    for i in range(1, 9):
        p = (frame or _frame)(path, seconds * i / 9.0)
        if not p or _flat(p):
            continue
        side = [p[r * 32 + c] for r in range(18) for c in (0, 1, 2, 29, 30, 31)]
        seen += 1
        lit += sum(side) / len(side) > 24
    return None if seen < 4 else lit >= 0.75 * seen


def another_program(inside, names, media, runtime):
    """What is inside a download is another programme altogether: '[Erai-raws] Diamond no Ace - 35' held 'Mother.Undercover.
    S01E03.720p.WEB.h264-EDITH', and it became Ace of Diamond S01E03. All three have to say so: no word of the show in the
    file's own name, audio that isn't Japanese, and a length that isn't the episode's. -> why or ''"""
    own = set(re.findall(r"[a-z]{3,}", parser.norm_title(re.sub(r"[._]", " ", re.split(r"(?i)\bS\d{1,2}E\d|\b\d{3,4}p\b|\[", inside or "", maxsplit=1)[0]))))
    show = set(re.findall(r"[a-z]{3,}", parser.norm_title(" ".join(n for n in names if n))))
    langs = {x.strip().lower() for x in str((media or {}).get("audioLanguages") or "").split("/") if x.strip()} - {"und", "zxx", "mul"}
    got, want = _minutes((media or {}).get("runTime")) or 0, float(runtime or 0)
    if len(own) < 2 or own & show or not langs or langs & {"jpn", "ja", "chi", "zho", "kor"} or not got or not want or 0.5 < got / want < 1.5:
        return ""
    return f"it is another programme: the file inside is '{(inside or '')[:80]}', {got:.0f} minutes long, audio {'/'.join(sorted(langs))}"


def _names_another_anime(rel, s, ep):
    """The guard's rule for releases named for another anime, asked again after the import: '[Erai-raws].Diamond.no.Ace-Act.II.
    Second.Season.Part.2-07' came in as S01E07 an hour before the guard could read dots. -> why or ''"""
    if not ep.get("seasonNumber"):
        return ""
    try:
        rel = hunter_original_title(rel)     # the Hunter files a push under the show's name; the release's own name tells
        sev, why = evaluate_grab_rules("sonarr", rel, s.get("title") or "", target_year=s.get("year"), already_out=True,
                                       target_ids={"tvdb_id": s.get("tvdbId"), "alt_titles": [a.get("title") for a in s.get("alternateTitles") or []]},
                                       episodes=[{"season": ep.get("seasonNumber"), "episode": ep.get("episodeNumber"), "absolute": ep.get("absoluteEpisodeNumber"),
                                                  "title": ep.get("title"), "air_date": ep.get("airDate")}])
    except Exception:
        return ""
    return why if sev == "blatant" and any(x in str(why) for x in ("Release is named for another anime", "The release is a film by its own name", "The release is part ", "The release is made for season ", "Release is the show of the same name", "The release is the show of the same name", "The release's name has the title of ")) else ""


def _stop_wrong_pack(h, s, seen):
    """The pack a wrong file came from leaves the queue first, or Sonarr imports the next copy from it at once: 'Yozakura Quartet
    - Tsuki ni Naku 01' came back three times. Only when the pack's own name is the other anime. -> bool"""
    dl = str(h.get("downloadId") or "")
    if not dl or dl in seen:
        return False
    seen.add(dl)
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}
    row = next((r for r in q.get("records") or [] if str(r.get("downloadId") or "") == dl), None)
    if not row or not _names_another_anime(row.get("title") or "", s, h.get("episode") or {}):
        return False
    blocklist_arr_queue_item("sonarr", queue_id=int(row["id"]), skip_redownload=True)
    print(f"[GUARD] {s.get('title')}: '{row.get('title')}' left the queue, it is another anime")
    return True


def remove_other_programs(days=14):
    """Imports of the last days that another_program names, or that the guard would refuse today as another anime. Downloads
    only, and never against AniDB's hash; the episode is searched again. -> removed"""
    since, done = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400)), 0
    shows, packs = {int(s["id"]): s for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []}, set()
    for h in http_pool.arr_req("sonarr", "GET", f"/api/v3/history/since?date={since}&eventType=downloadFolderImported&includeEpisode=true", timeout=90) or []:
        d, s = h.get("data") or {}, shows.get(int(h.get("seriesId") or 0))
        inside = os.path.splitext(os.path.basename(str(d.get("droppedPath") or "").replace("\\", "/")))[0]
        if h.get("eventType") != "downloadFolderImported" or not s or not str(d.get("fileId") or "").isdigit() or not inside:
            continue
        names = [s.get("title")] + [a.get("title") for a in s.get("alternateTitles") or []]
        probe = {"audioLanguages": "eng", "runTime": "9:59:00"}
        other = _names_another_anime(h.get("sourceTitle") or "", s, h.get("episode") or {})
        ep = h.get("episode") or {}
        film = _is_another_you_have(inside, None, s.get("title") or "", ep.get("title") or "", _your_films()) if not other and int(ep.get("seasonNumber") or 0) else None
        if not other and not film and not another_program(inside, names, probe, 24):
            continue        # the name alone clears it: nearly all of them
        fid = int(d["fileId"])
        try:
            f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=30) or {}
            if film:    # 'Digimon.Adventure.02.Digimon.Hurricane.Touchdown', 65 minutes, became S01E02
                long = _minutes((f.get("mediaInfo") or {}).get("runTime"))
                if long >= 2.2 * max(int(ep.get("runtime") or 0), int(s.get("runtime") or 0), 20) and _is_another_you_have(inside, long, s.get("title") or "", ep.get("title") or "", _your_films()):
                    other = f"It is the film '{film}', {int(long)} minutes long, not an episode"
            why = other or another_program(inside, names + list(_anidb_titles(s.get("tvdbId")) or []), f.get("mediaInfo"), s.get("runtime") or 24)
            if not why or users_own_file("sonarr", fid) or _hash_says(f):
                continue
            m = re.search(r"S(\d+)E(\d+)", f.get("relativePath") or "")
            key, lbl = f"program:sonarr:{fid}", m.group(0) if m else str(fid)
            upsert_arr_audit(key, "post_hash", "sonarr", "blatant", s["title"], lbl, inside, why, arr_file_id=fid)
            if other:
                _stop_wrong_pack(h, s, packs)
            delete_arr_bad_file("sonarr", fid, audit_key=key, trigger_search=True)
            done += 1
            print(f"[GUARD] Removed {s['title']} {lbl}: {why}")
        except Exception as ex:
            if "404" not in str(ex):
                print(f"[WARN] Another programme check #{fid}: {str(ex)[:140]}")
    return done


def remove_remake_files():
    """The files remake_suspects names, when a later anime carries the show's whole name, the picture fills the width and
    AniDB's hash doesn't say it is the old episode. Downloads only, never your own; the episode is searched again. -> removed"""
    import shutil
    if not shutil.which("ffmpeg"):
        return 0
    done = 0
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        year = int(s.get("year") or 0)
        if not year or year > 2002 or not (s.get("statistics") or {}).get("episodeFileCount"):
            continue
        later = [t for t in animedb.longer_titles(parser.norm_title(s.get("title") or "")) if int(t.get("year") or 0) >= max(2008, year + 8) and str(t.get("type") or "").upper() in ("TV", "ONA")]
        if not later:
            continue
        for f in remake_suspects(http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(s['id'])}", timeout=60) or [], year):
            fid = int(f["id"])
            try:
                if not downloaded_file("sonarr", fid) or users_own_file("sonarr", fid) or _hash_says(f) or not _fills_the_width(f["path"], _minutes(f["mediaInfo"].get("runTime")) * 60):
                    continue
                m = re.search(r"S(\d+)E(\d+)", f.get("relativePath") or "")
                key, lbl = f"remake:sonarr:{fid}", m.group(0) if m else str(fid)
                why = f"widescreen, {f['mediaInfo'].get('runTime')} long, among 4:3 episodes of {s['title']} ({year}): a remake's episode ('{later[0]['title']}', {later[0].get('year')})"
                upsert_arr_audit(key, "post_hash", "sonarr", "blatant", s["title"], lbl, f.get("sceneName") or os.path.basename(f["path"]), why, arr_file_id=fid)
                delete_arr_bad_file("sonarr", fid, audit_key=key, trigger_search=True)
                done += 1
                print(f"[GUARD] Removed {s['title']} {lbl}: {why}")
            except Exception as ex:
                print(f"[WARN] Remake check #{fid}: {str(ex)[:140]}")
    return done


def _hash_says(f):
    """AniDB itself knows this very file: its link is no guess. -> bool"""
    r = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(os.path.basename(str(f.get('path') or '')), safe='')}", timeout=20)
    rows = r.get("List", []) if isinstance(r, dict) else (r or [])
    if not rows:
        return False
    # the link itself says who made it: a file still in Pending has none, and was taken for one AniDB knows
    full = http_pool.shoko_req("GET", f"/api/v3/File/{int(rows[0]['ID'])}?include=XRefs", timeout=20) or {}
    return any(str(e.get("Source") or "").lower() == "anidb" for x in full.get("SeriesIDs") or [] for e in x.get("EpisodeIDs") or [])


def remove_same_picture(days=14):
    """'Toradora.S00E06.OVA' taken for the recap was the Bento OVA, which is there as S00E05: the same length and the same
    picture. Downloads of the last two weeks only, never your own. -> removed"""
    import shutil
    if not shutil.which("ffmpeg"):
        return 0
    since, done = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"), 0
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS same_picture (a INTEGER, b INTEGER, same INTEGER, PRIMARY KEY (a, b))")
        seen = {(r["a"], r["b"]): r["same"] for r in c.execute("SELECT * FROM same_picture")}
    shows = {}
    for h in http_pool.arr_req("sonarr", "GET", f"/api/v3/history/since?date={since}&eventType=downloadFolderImported&includeEpisode=true", timeout=90) or []:
        fid, ep = str((h.get("data") or {}).get("fileId") or ""), h.get("episode") or {}
        if not fid.isdigit() or h.get("eventType") != "downloadFolderImported" or int(ep.get("seasonNumber") or 0) != 0 or int(ep.get("episodeFileId") or 0) != int(fid):
            continue
        fid, sid = int(fid), int(h["seriesId"])
        try:
            if sid not in shows:
                shows[sid] = ({int(f["id"]): f for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=60) or [] if int(f.get("seasonNumber") or 0) == 0},
                              {int(e["episodeFileId"]): e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}&seasonNumber=0", timeout=60) or [] if e.get("episodeFileId")})
            files, slots = shows[sid]
            mins = {i: _minutes((f.get("mediaInfo") or {}).get("runTime")) for i, f in files.items()}
            dropped = os.path.basename(str((h.get("data") or {}).get("droppedPath") or "")) or h.get("sourceTitle") or ""
            twin = None
            for o in files:
                if o == fid or fid not in files or o not in slots or not _copy_of_special(dropped, ep.get("title") or "", mins[fid], int(ep.get("runtime") or 0), mins[o], int(slots[o].get("runtime") or 0)):
                    continue
                if (fid, o) not in seen:
                    seen[(fid, o)] = int(same_picture(files[fid]["path"], files[o]["path"], mins[fid] * 60))
                    with db.db_conn() as c:
                        c.execute("INSERT OR REPLACE INTO same_picture VALUES (?,?,?)", (fid, o, seen[(fid, o)]))
                if seen[(fid, o)]:
                    twin = slots[o]
                    break
            if not twin or not downloaded_file("sonarr", fid) or users_own_file("sonarr", fid):
                continue
            ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
            key, lbl = f"samepic:sonarr:{fid}", f"S00E{int(ep.get('episodeNumber') or 0):02d} - {ep.get('title')}"
            why = f"the picture is that of S00E{int(twin['episodeNumber']):02d} '{twin.get('title')}', which you have"
            upsert_arr_audit(key, "post_hash", "sonarr", "blatant", ser.get("title") or "", lbl, dropped, f"Not this special: {why}", arr_file_id=fid)
            delete_arr_bad_file("sonarr", fid, audit_key=key)
            files.pop(fid, None)
            done += 1
            print(f"[GUARD] Removed {ser.get('title')} {lbl}: {why} ({dropped[:80]})")
        except Exception as ex:
            print(f"[WARN] Same picture #{fid}: {str(ex)[:140]}")
    return done


def remove_same_named_imports(days=14):
    """Files of the last two weeks that are an episode of another show with the same name, by the name they were downloaded
    under. Shoko's hash finds most of them; these two it didn't know at all. Downloads only, never your own. -> removed"""
    lib, done = _sonarr_names(), 0
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    for title, sid in lib:
        if not _same_named(title, lib):
            continue
        fresh = {int(f["id"]) for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=60) or [] if str(f.get("dateAdded") or "") >= since}
        if not fresh:
            continue
        named = {}
        for h in http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={sid}", timeout=60) or []:
            fid = str((h.get("data") or {}).get("fileId") or "")
            if h.get("eventType") == "downloadFolderImported" and fid.isdigit():
                named[int(fid)] = h.get("sourceTitle") or ""
        slots = {}
        for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []:
            slots.setdefault(int(e.get("episodeFileId") or 0), []).append(e)
        for fid in sorted(fresh & set(named)):
            es = slots.get(fid) or []
            if len(es) != 1:
                continue
            why = _title_of_same_named(named[fid], title, {"season": es[0].get("seasonNumber"), "title": es[0].get("title")}, lib)
            if not why or not downloaded_file("sonarr", fid) or users_own_file("sonarr", fid):
                continue
            key = f"samename:sonarr:{fid}"
            upsert_arr_audit(key, "post_hash", "sonarr", "blatant", title, f"S{int(es[0]['seasonNumber']):02d}E{int(es[0]['episodeNumber']):02d}",
                             named[fid], why, arr_file_id=fid)
            try:
                delete_arr_bad_file("sonarr", fid, audit_key=key, trigger_search=True)
                done += 1
                print(f"[GUARD] Removed {title}: {named[fid][:90]} ({why})")
            except Exception as ex:
                print(f"[WARN] Same-name file #{fid} not removed: {str(ex)[:140]}")
    return done


def _no_research(reason):
    """Refusals that a new search would only repeat: a special reached through a name or number it shares with the
    show (Honey and Clover S00E01 by absolute 12; Pokémon: The Arceus Chronicles S00E01 has the show's own name and
    was refused three times in a row, one re-search after another). The Hunter looks for these by their own title."""
    r = str(reason or "")
    return r.startswith("Grabbed for special") or r.startswith("The special S00E") or ("the show of the same name from" in r and "you have too" in r)


def _refused_often(audit_key, times=4, hours=6):
    """Four refusals for one episode in six hours: Sonarr's own search only brings more of the same (forty 'Lupin III - Part 6'
    in a row for the 1971 episode 6). The Hunter goes on looking for it by its own rules. -> bool"""
    with db.db_conn() as c:
        r = c.execute("SELECT arr_type, title, target_label FROM arr_audits WHERE audit_key=?", (audit_key,)).fetchone()
        if not r or not re.match(r"S\d+E\d+", r["target_label"] or ""):
            return False
        n = c.execute("SELECT COUNT(*) FROM arr_audits WHERE arr_type=? AND title=? AND substr(target_label,1,6)=? AND status='blocklisted' AND updated_at>datetime('now', ?)",
                      (r["arr_type"], r["title"], r["target_label"][:6], f"-{int(hours)} hours")).fetchone()[0]
    return n >= times - 1


def blocklist_arr_queue_item(arr_type, queue_id=None, download_id="", release_title="", audit_key=None, skip_redownload=False):
    qid = int(queue_id) if queue_id else find_queue_item_id(arr_type, download_id, release_title)
    if not qid:
        raise RuntimeError(f"Item is no longer in {arr_type} queue (may have already finished importing)")
    if audit_key and not skip_redownload:
        skip_redownload = _refused_often(audit_key)
    keep = False
    try:
        q = http_pool.arr_req(arr_type, "GET", "/api/v3/queue?pageSize=2000", timeout=30) or {}
        keep = any(int(r.get("id") or 0) == qid and config.seed_protected(r.get("indexer")) for r in q.get("records") or [])
    except Exception:
        keep = True   # unsure where it came from: keep it seeding rather than risk a private tracker's rules
    http_pool.arr_req(arr_type, "DELETE", f"/api/v3/queue/{qid}?removeFromClient={'false' if keep else 'true'}&blocklist=true&skipRedownload={'true' if skip_redownload else 'false'}",
                      timeout=20)
    if audit_key:
        with db.db_conn() as c:
            c.execute("UPDATE arr_audits SET status='blocklisted', queue_id=?, updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (qid, audit_key))
    config.diag_log("BLOCKLIST", f"Removed & blocklisted {arr_type} queue #{qid}")
    return qid


def _find_grab_history_ids(arr_type, parent_id, arr_file_id, ep_ids=None, file_bn=""):
    known = origin.get(arr_type, arr_file_id)
    if known:
        # a file the matcher moved: its grab is the one with its own download id, never the grab of the slot it sits in now
        if not known.get("download_id"):
            return []
        try:
            path = f"/api/v3/history/series?seriesId={int(parent_id)}" if arr_type == "sonarr" else f"/api/v3/history/movie?movieId={int(parent_id)}"
            hraw = http_pool.arr_req(arr_type, "GET", path, timeout=15)
            recs = hraw.get("records", []) if isinstance(hraw, dict) else (hraw or [])
            return [int(r["id"]) for r in recs if str(r.get("eventType") or "").lower() in ("grabbed", "1") and r.get("id")
                    and str(r.get("downloadId") or "") == known["download_id"]][:1]   # one per download (a pack has one per episode)
        except Exception as ex:
            print(f"[WARN] Grab history lookup failed ({arr_type} #{arr_file_id}): {ex}")
            return []
    try:
        path = f"/api/v3/history/series?seriesId={int(parent_id)}" if arr_type == "sonarr" else f"/api/v3/history/movie?movieId={int(parent_id)}"
        hraw = http_pool.arr_req(arr_type, "GET", path, timeout=15)
        recs = hraw.get("records", []) if isinstance(hraw, dict) else (hraw or [])
        recs.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
        dl_ids, fid_s, bn_l = set(), str(arr_file_id), (file_bn or "").lower()
        for r in recs:
            if str(r.get("eventType") or "").lower() in ("downloadfolderimported", "3"):
                data = r.get("data") or {}
                if not isinstance(data, dict):
                    data = {}
                imp_bn = os.path.basename(str(data.get("importedPath") or "").replace("\\", "/")).lower()
                if str(data.get("fileId") or "") == fid_s or (bn_l and imp_bn == bn_l):
                    if r.get("downloadId"):
                        dl_ids.add(str(r["downloadId"]))
        grab_ids, ep_set = [], set(ep_ids or [])
        for r in recs:
            if str(r.get("eventType") or "").lower() in ("grabbed", "1") and r.get("id"):
                if dl_ids and str(r.get("downloadId") or "") in dl_ids:
                    grab_ids.append(int(r["id"]))
        if not grab_ids:
            for r in recs:
                if str(r.get("eventType") or "").lower() in ("grabbed", "1") and r.get("id"):
                    if arr_type == "radarr" or (ep_set and r.get("episodeId") in ep_set):
                        grab_ids.append(int(r["id"]))
                        break
        return grab_ids[:2]
    except Exception as ex:
        print(f"[WARN] Grab history lookup failed ({arr_type} #{arr_file_id}): {ex}")
        return []


def keep_file(path, why=""):
    """You decided this file stays beside another copy of the same episode (Samurai Girls' uncut episode 12): nothing
    automatic removes it."""
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS kept_files (name TEXT PRIMARY KEY, why TEXT, at INTEGER)")
        c.execute("INSERT OR REPLACE INTO kept_files VALUES (?,?,?)", (os.path.basename(path), why[:300], int(time.time())))


def protected_show(tvdb_id):
    """A show whose files are never replaced or removed (Gundam SEED and SEED Destiny: the 480i set beside the HD
    remaster). The list is the setting 'protected_shows', TVDB ids. -> bool"""
    try:
        return int(tvdb_id or 0) in {int(x) for x in json.loads(db.get_setting("protected_shows", "[]") or "[]")}
    except Exception:
        return False


def guard_delete(arr_type, arr_file_id):
    """The last check before any automatic delete, whoever asks: raises when the file is on the keep list or belongs to a
    protected show."""
    if _is_kept(arr_type, arr_file_id):
        raise RuntimeError(f"{arr_type} file #{arr_file_id} is on your keep list or its show is protected: not deleted")


def shield_protected():
    """Sonarr upgrades monitored episodes by itself from its feeds: in a protected show, episodes that have a file are not
    monitored. -> episodes changed"""
    n = 0
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or [] if config.ANIME_SONARR_URL else []:
        if protected_show(s.get("tvdbId")):
            ids = [int(e["id"]) for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=60) or [] if e.get("hasFile") and e.get("monitored")]
            if ids:
                arrs.monitor(ids, False)
                n += len(ids)
    return n


def _close_kept_duplicates():
    """'Two copies of one episode' is no finding when you chose to keep both."""
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT audit_key, arr_type, arr_file_id FROM arr_audits WHERE status='open' AND stage='dup_same' AND arr_file_id IS NOT NULL")]
    for r in rows:
        if _is_kept(r["arr_type"], r["arr_file_id"]):
            with db.db_conn() as c:
                c.execute("UPDATE arr_audits SET status='alt_order', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (r["audit_key"],))


def _is_kept(arr_type, arr_file_id):
    try:
        with db.db_conn() as c:
            names = {r[0] for r in c.execute("SELECT name FROM kept_files")}
    except Exception:
        names = set()   # no such table: nothing was ever kept
    shows = db.get_setting("protected_shows", "[]") not in ("", "[]", None)
    if not names and not shows:
        return False
    try:
        f = http_pool.arr_req(arr_type, "GET", f"/api/v3/{'moviefile' if arr_type == 'radarr' else 'episodefile'}/{int(arr_file_id)}", timeout=30) or {}
    except Exception:
        return True    # can't tell which file it is: not deleted this time
    if os.path.basename(f.get("path") or "") in names:
        return True
    if shows and arr_type == "sonarr" and f.get("seriesId"):
        try:
            return protected_show((http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{int(f['seriesId'])}", timeout=30) or {}).get("tvdbId"))
        except Exception:
            return True
    return False


def users_own_file(arr_type, arr_file_id):
    """The file was moved in from a folder in your own library (the app's 'adopt' or your own manual import), not
    downloaded. Your own files are never deleted automatically (SEED Destiny's hchcsen 480i episodes had been adopted
    from your folder and were deleted as a 'second release'; Sonarr has no recycle bin). Only a file proven to be a
    download is not yours: one with no import record (dropped into the show's folder, found by a rescan), or a lookup
    that failed, counts as your own. A file on your keep list counts too. -> bool"""
    if _is_kept(arr_type, arr_file_id):
        return True
    if _import_origin(arr_type, arr_file_id) == "download":
        return False
    known = origin.get(arr_type, arr_file_id) or {}   # a file this app moved: its new record has no import of its own
    dropped = str(known.get("dropped_path") or "")
    try:
        in_library = any(dropped.startswith(r) for r in _arr_roots(arr_type))
    except Exception:
        return True
    return not (known.get("download_id") and dropped and not in_library)


def downloaded_file(arr_type, arr_file_id):
    """Sonarr/Radarr's import record says the file came in from a download, not from your library. Unknown -> False."""
    return _import_origin(arr_type, arr_file_id) == "download"


def _arr_roots(arr_type):
    return [r for r in (str(x.get("path") or "").rstrip("/") + "/" for x in config.ttl_cached(
        f"arr_roots:{arr_type}", 3600, lambda: http_pool.arr_req(arr_type, "GET", "/api/v3/rootfolder", timeout=20) or [])) if r != "/"]


def _import_origin(arr_type, arr_file_id):
    """Where Sonarr/Radarr's import record says the file was dropped from: 'library' (inside one of their root
    folders), 'download' (anywhere else), or None when there is no record."""
    try:
        f = http_pool.arr_req(arr_type, "GET", f"/api/v3/{'episodefile' if arr_type == 'sonarr' else 'moviefile'}/{int(arr_file_id)}", timeout=15) or {}
        roots = _arr_roots(arr_type)
        parent = f.get("seriesId") if arr_type == "sonarr" else f.get("movieId")
        path = f.get("path") or ""
        if not parent or not path:
            return None
        q = f"/api/v3/history/series?seriesId={int(parent)}&eventType=3" if arr_type == "sonarr" else f"/api/v3/history/movie?movieId={int(parent)}&eventType=3"
        q = q.replace("&eventType=3", "")
        hist = http_pool.arr_req(arr_type, "GET", q, timeout=30) or []
        # follow renames back to the path the file had when it was imported
        names = {path}
        for _ in range(5):
            more = {(h.get("data") or {}).get("sourcePath") for h in hist
                    if str(h.get("eventType") or "").lower().endswith("renamed") and (h.get("data") or {}).get("path") in names}
            more = {m for m in more if m} - names
            if not more:
                break
            names |= more
        for h in hist:
            d = h.get("data") or {}
            if str(h.get("eventType") or "") in ("downloadFolderImported", "3") and (d.get("importedPath") or "") in names:
                dropped = d.get("droppedPath") or ""
                if not dropped:
                    return None
                return "library" if any(dropped.startswith(r) for r in roots) else "download"
    except Exception:
        return None
    return None


def _record_delete(arr_type, fid, audit_key, why=""):
    """Every file this app deletes is written down with its path and the caller, so 'who deleted this?' always has
    an answer (Gundam ZZ's two Frag specials: Sonarr only says 'Manual', and the app's own log was gone after a
    restart). Kept two years: the Hunter also reads it (groups that number a show's seasons their own way)."""
    try:
        import inspect
        caller = " < ".join(f.function for f in inspect.stack()[2:5])
        path = ""
        try:
            ef = http_pool.arr_req(arr_type, "GET", f"/api/v3/{'episodefile' if arr_type == 'sonarr' else 'moviefile'}/{int(fid)}", timeout=15) or {}
            path = str(ef.get("path") or ef.get("relativePath") or "")
        except Exception:
            pass
        reason = why
        if audit_key and not reason:
            with db.db_conn() as c:
                r = c.execute("SELECT reason FROM arr_audits WHERE audit_key=?", (audit_key,)).fetchone()
                reason = (r["reason"] if r else "") or ""
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS delete_log (ts INTEGER, arr TEXT, file_id INTEGER, path TEXT, caller TEXT, reason TEXT)")
            c.execute("INSERT INTO delete_log VALUES (?,?,?,?,?,?)", (int(time.time()), arr_type, int(fid), path, caller, (reason or "")[:500]))
            c.execute("DELETE FROM delete_log WHERE ts < ?", (int(time.time()) - 730 * 86400,))
    except Exception as ex:
        print(f"[WARN] delete log: {ex}")


def delete_arr_bad_file(arr_type, arr_file_id, audit_key=None, trigger_search=False, blocklist=True, unmonitor=False):
    if not arr_file_id:
        raise RuntimeError("No episodeFileId / movieFileId recorded on this audit row")
    fid = int(arr_file_id)
    guard_delete(arr_type, fid)
    _record_delete(arr_type, fid, audit_key)
    ep_ids, parent_id, file_bn, was_monitored = [], None, "", []
    # Already gone (Auto-Guard, Sonarr or a person removed it since the plan was made): nothing to delete, close the alert
    try:
        http_pool.arr_req(arr_type, "GET", f"/api/v3/{'episodefile' if arr_type == 'sonarr' else 'moviefile'}/{fid}", timeout=15)
    except Exception as ex:
        if "404" in str(ex) or "does not exist" in str(ex):
            if audit_key:
                with db.db_conn() as c:
                    c.execute("UPDATE arr_audits SET status='resolved', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (audit_key,))
            return f"{arr_type} file #{fid} was already removed; alert closed."
    if trigger_search or blocklist or unmonitor:
        try:
            if arr_type == "sonarr":
                ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=15)
                parent_id = ef.get("seriesId")
                file_bn = os.path.basename(str(ef.get("relativePath") or ef.get("path") or "").replace("\\", "/"))
                if parent_id:
                    eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={parent_id}", timeout=15) or []
                    ep_ids = [int(e["id"]) for e in eps if e.get("episodeFileId") == fid]
                    was_monitored = [int(e["id"]) for e in eps if e.get("episodeFileId") == fid and e.get("monitored")]
            else:
                mf = http_pool.arr_req("radarr", "GET", f"/api/v3/moviefile/{fid}", timeout=15)
                parent_id = mf.get("movieId")
                file_bn = os.path.basename(str(mf.get("relativePath") or mf.get("path") or "").replace("\\", "/"))
                if parent_id:
                    mv = http_pool.arr_req("radarr", "GET", f"/api/v3/movie/{int(parent_id)}", timeout=15) or {}
                    was_monitored = [int(parent_id)] if mv.get("monitored") else []
        except Exception as ex:
            # without it the slot can't be searched, unmonitored or its release blocklisted: the file would just be gone
            raise RuntimeError(f"{arr_type} file #{fid} not deleted: could not look up its episode first ({str(ex)[:120]})")

    grab_ids = _find_grab_history_ids(arr_type, parent_id, fid, ep_ids, file_bn) if (blocklist and parent_id) else []
    early_unmon = False
    if unmonitor and arr_type == "sonarr" and ep_ids and not early_unmon:
        # Unmonitor FIRST: marking the grab failed makes Sonarr search for a replacement at once ('Redownload failed'),
        # and while the episode is still monitored it grabs the same wrong release again (Moriarty OVA 1/2 came back
        # two minutes after being deleted)
        try:
            arrs.monitor(ep_ids, False)
            early_unmon = True
        except Exception as ex:
            print(f"[WARN] Unmonitor before delete failed ({fid}): {ex}")
    ep_path = f"/api/v3/episodefile/{fid}" if arr_type == "sonarr" else f"/api/v3/moviefile/{fid}"
    try:
        http_pool.arr_req(arr_type, "DELETE", ep_path, timeout=120)   # a big file on the array takes Sonarr over 20 s: 'timed out' left it unblocked and unsearched
    except Exception as ex:
        if "404" not in str(ex) and "does not exist" not in str(ex):
            raise
        # removed in the meantime (two Auto-Guard passes at once): the goal is reached
    if audit_key:
        with db.db_conn() as c:
            c.execute("UPDATE arr_audits SET status='deleted', fix_action=?, updated_at=CURRENT_TIMESTAMP WHERE audit_key=?",
                      ("search" if trigger_search else ("unmonitor" if unmonitor else "delete_only"), audit_key))

    bl_cnt = 0
    if unmonitor and arr_type == "sonarr" and early_unmon:
        # Marking the grab failed makes Sonarr search those episodes again at once, monitored or not, and the same
        # release turns up on another indexer (Moriarty OVA 1 came back twice). Unmonitored is enough: nothing
        # searches an unmonitored episode on its own.
        grab_ids = []
    for gid in grab_ids:
        try:
            http_pool.arr_req(arr_type, "POST", f"/api/v3/history/failed/{gid}", payload={}, timeout=60)
            bl_cnt += 1
        except Exception as ex:
            print(f"[WARN] Blocklist history/failed/{gid} failed: {ex}")

    searched = ""
    if trigger_search and was_monitored:
        # 'Unmonitor deleted episodes/movies' (Media Management) flips monitoring off when we delete the file,
        # so the replacement is never grabbed. Put back what was monitored before the delete.
        time.sleep(2)   # let the *Arr finish its own delete handling first
        try:
            if arr_type == "sonarr":
                arrs.monitor(was_monitored, True)
            else:
                http_pool.arr_req("radarr", "PUT", "/api/v3/movie/editor", payload={"movieIds": was_monitored, "monitored": True}, timeout=15)
        except Exception as ex:
            print(f"[WARN] Re-monitor after delete failed ({arr_type} #{fid}): {ex}")
    if trigger_search:
        try:
            if arr_type == "sonarr" and ep_ids:
                http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": ep_ids}, timeout=15)
                searched = f" & searched ({len(ep_ids)} ep)"
            elif arr_type == "radarr" and parent_id:
                http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={"name": "MoviesSearch", "movieIds": [int(parent_id)]}, timeout=15)
                searched = f" & searched movie #{parent_id}"
        except Exception as ex:
            searched = f" (search failed: {ex})"
    unmon_str = f" + unmonitored ({len(ep_ids)} ep)" if early_unmon else ""
    if unmonitor and arr_type == "sonarr" and ep_ids:
        try:
            arrs.monitor(ep_ids, False)
            unmon_str = f" + unmonitored ({len(ep_ids)} ep)"
        except Exception as ex:
            unmon_str = f" (unmonitor failed: {ex})"
    try:
        http_pool.shoko_req("GET", "/api/v3/Action/RemoveMissingFiles/true", timeout=20)
    except Exception:
        pass
    bl_str = f" + blocklisted ({bl_cnt})" if bl_cnt else (" (not marked failed: unmonitored instead, so Sonarr doesn't re-grab it)" if (unmonitor and early_unmon) else (" (no grab record to blocklist)" if blocklist else ""))
    msg = f"Deleted {arr_type} file #{fid}{bl_str}{unmon_str}{searched}"
    config.diag_log("DELETE_BL", msg)
    return msg


def _own_name_grab(title, download_id):
    """Sent by the specials search under the special's own anime name: 'Tonikaku Kawaii Joshikou-hen' is a spin-off of its own,
    and also Tonikawa's specials 2 and 3. The name differs on purpose; the file's hash still says whether it is right. -> bool"""
    from . import ova
    return bool(ova.grab_for(title, download_id))


def handle_arr_grab_webhook(body):
    rel_obj = body.get("release") or {}
    release_title = str(rel_obj.get("releaseTitle") or body.get("sourceTitle") or "").strip()
    download_id = str(body.get("downloadId") or "").strip()
    if not release_title:
        return "Grab ignored (no releaseTitle)"

    if body.get("movie"):
        arr_type = "radarr"
        m = body["movie"]
        title = m.get("title") or "Unknown Movie"
        target_label = f"{title} ({m.get('year') or '?'}) [tmdb-{m.get('tmdbId') or '?'}]"
        sev, rsn = evaluate_grab_rules("radarr", release_title, title, target_year=m.get("year"), target_ids={"tmdb_id": m.get("tmdbId"), "imdb_id": m.get("imdbId")}, movie_meta=m)
    elif body.get("series"):
        arr_type = "sonarr"
        release_title = hunter_original_title(release_title)
        s = body["series"]
        title = s.get("title") or "Unknown Series"
        eps = [{"season": e.get("seasonNumber"), "episode": e.get("episodeNumber"), "absolute": e.get("absoluteEpisodeNumber"), "title": e.get("title"), "air_date": e.get("airDate") or (str(e.get("airDateUtc") or "")[:10] or None)} for e in (body.get("episodes") or [])]
        ep_lbls = [f"S{int(e['season']):02d}E{int(e['episode']):02d} ({e['title'] or 'TBA'}, {e['air_date'] or 'no date'})" for e in eps[:3] if e.get("season") is not None and e.get("episode") is not None]
        target_label = ", ".join(ep_lbls) + (f" (+{len(eps)-3} more)" if len(eps) > 3 else "") if ep_lbls else title
        sev, rsn = evaluate_grab_rules("sonarr", release_title, title, target_year=s.get("year"), target_ids={"tvdb_id": s.get("tvdbId"), "tmdb_id": s.get("tmdbId"), "imdb_id": s.get("imdbId")}, episodes=eps)
        if not sev and s.get("id"):
            # checked at grab time too: a small usenet file imports before the next queue scan (Honey and Clover:
            # '[EJF] Honey and Clover - 12' was in S00E01 a minute after the grab)
            try:
                ab = special_by_shared_absolute(release_title, eps, s.get("id"))
            except Exception:
                ab = ""
            if ab:
                sev, rsn = "blatant", ab
    else:
        return "Grab ignored (unrecognized payload)"

    if sev and arr_type == "sonarr" and _own_name_grab(rel_obj.get("releaseTitle") or body.get("sourceTitle"), download_id):
        sev = ""
    if not sev:
        print(f"[GRAB-OK] {arr_type}: {title} <- {release_title[:90]}")
        return f"Grab OK: {title}"

    audit_key = f"grab:{arr_type}:{download_id or parser.norm_title(release_title)[:60]}"
    was_new = upsert_arr_audit(audit_key, "pre_rename", arr_type, sev, title, target_label, release_title, rsn, queue_id=None, download_id=download_id)
    msg_log = f"[GRAB-FLAGGED:{sev.upper()}] {arr_type} {title} | {target_label} <- {release_title} | {rsn}"
    print(msg_log)
    config.diag_log("GRAB", msg_log)

    auto_bl = was_new and (db.get_setting("auto_blocklist_arr", "false").lower() == "true") and (sev == "blatant")
    def _post_grab():
        for wait_s in (3, 5, 8):
            time.sleep(wait_s)
            qid = find_queue_item_id(arr_type, download_id, release_title)
            if qid:
                with db.db_conn() as c:
                    c.execute("UPDATE arr_audits SET queue_id=?, updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (qid, audit_key))
                if auto_bl:
                    try:
                        blocklist_arr_queue_item(arr_type, queue_id=qid, audit_key=audit_key, skip_redownload=_no_research(rsn))
                        print(f"[AUTO-BLOCKLIST] Killed & blocklisted {arr_type} queue #{qid}: {release_title}")
                    except Exception as ex:
                        print(f"[WARN] Auto-blocklist failed for {arr_type} queue #{qid}: {ex}")
                return
    threading.Thread(target=_post_grab, daemon=True).start()
    return f"Flagged ({sev}) pre-rename grab for {title}" + (" — auto-blocklist queued!" if auto_bl else "")


# Words only ('2nd Season', 'Season 2'): an 'S02E03' tag can be scene numbering that Sonarr maps to another season on purpose
_RE_REL_SEASON = re.compile(r"(?i)\b(\d{1,2})(?:st|nd|rd|th)\s+season\b|\bseason\s+(\d{1,2})\b")


def release_season_conflict(rel, eps, series_seasons):
    """The release names its own season ('Souten no Ken - Regenesis 2nd Season - 03') and the show has that season in
    Sonarr, but it was grabbed for another season's episodes (the missing 2006 S01). -> reason or ''"""
    part = re.search(r"\bPart[ ._]*0*(\d{1,2})\b", rel or "", re.I)
    if part and eps and len(eps) == 1 and int(part[1]) >= 2 and int(part[1]) in set(series_seasons or []) and not re.search(r"\bS\d{1,2}[ ._]?E\d", rel or "", re.I):
        # 'Lupin III - Part 6 - 18' was taken for the 1971 S01E06, its 'Part 6' being the only 6 in it: six times in 2023,
        # and the file stood there for three years
        n, e = int(part[1]), eps[0]
        if int(e.get("season") or 0) not in (0, n) and int(e.get("episode") or 0) == n and not re.search(r"\bpart\b", str(e.get("title") or ""), re.I):
            return f"Release is Part {n}, this show's season {n}, but was grabbed for S{int(e['season']):02d}E{n:02d}: the {n} is the part, not the episode"
    m = _RE_REL_SEASON.search(rel or "")
    if not m or not eps:
        return ""
    rs = int(next(g for g in m.groups() if g))
    tgt = {int(e.get("season") or 0) for e in eps if e.get("season") is not None}
    if not tgt or 0 in tgt or rs in tgt or rs not in set(series_seasons or []):
        return ""
    lbl = ", ".join(f"S{int(e['season']):02d}E{int(e['episode']):02d}" for e in eps[:3] if e.get("episode") is not None)
    return f"Release is season {rs} ('{m.group(0)}') but was grabbed for {lbl}; this show has its own season {rs} in Sonarr"


def _names_other_special(rel, ep, series_id, specials=None, show=""):
    """'Attack on Titan S00E01 - Ilse's Notebook' for S00E01 'Since That Day': the number fits, the title is S00E07's. -> its title or None"""
    try:
        specials = specials if specials is not None else config.ttl_cached(f"sonarr_s00:{int(series_id)}", 600, lambda: http_pool.arr_req(
            "sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}&seasonNumber=0", timeout=30) or [])
    except Exception:
        return None
    hits = [e["title"] for e in specials if int(e.get("episodeNumber") or 0) != int(ep.get("episode") or 0) and e.get("title")
            and (_carries_title(rel, e["title"], show) or _carries_title(rel, e["title"].split(":")[0], show))]
    mine = set(parser.norm_title(ep.get("title") or "").split())
    return hits[0] if hits and not set(parser.norm_title(hits[0].split(":")[0]).split()) <= mine else None


def special_by_shared_absolute(rel, eps, series_id):
    """A release numbered N grabbed for a special whose TVDB absolute number is also N, when a regular episode has
    absolute number N too (or the release names its own season, 'Hachimitsu to Clover II - 12'): Sonarr picked the
    special by the shared absolute number, the file is the regular episode. -> reason or ''"""
    if not eps or len(eps) != 1 or int(eps[0].get("season") or 0) != 0 or not series_id:
        return ""
    p = parser.parse_anime_filename(rel or "")
    if p.get("season") == 0 and not _carries_a_part(rel, eps[0].get("title")):
        show = next((s.get("title") or "" for s in clients.sonarr_series_list() if int(s.get("id") or 0) == int(series_id)), "") if config.ANIME_SONARR_URL else ""
        # by every name of the show: 'Urusei Yatsura' alone was read as 'Urusei Yatsura 1', Sonarr calling the show Those Obnoxious Aliens
        ser = next((s for s in clients.sonarr_series_list() if int(s.get("id") or 0) == int(series_id)), {}) if show else {}
        show = " ".join([show] + [a.get("title") or "" for a in ser.get("alternateTitles") or []] + list(_anidb_titles(ser.get("tvdbId")) or []) if show else [])
        other = _names_other_special(rel, eps[0], series_id, show=show) if show else None
        if other:
            return f"The special S00E{int(eps[0].get('episode') or 0):02d} is '{eps[0].get('title')}'; this release is '{other}'"
    if eps[0].get("absolute") is None or p.get("season") == 0 or re.search(r"[ _-]\d{1,3}\.5(?!\d)", rel or ""):
        return ""       # 'S00E01' says special, '12.5' lies between two episodes
    n = p.get("episode")
    if n is None or int(n) != int(eps[0]["absolute"]):
        return ""
    if parser.titles_genuinely_match(eps[0].get("title") or "", rel):
        return ""   # the release names the special itself
    try:
        all_eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=30) or []
    except Exception:
        return ""
    reg = [e for e in all_eps if int(e.get("seasonNumber") or 0) > 0 and (e.get("absoluteEpisodeNumber") == int(n) or int(e.get("episodeNumber") or 0) == int(n))
           and (not p.get("season") or int(e.get("seasonNumber") or 0) == int(p["season"]))]    # 'S01E12' of a season of 11 is the special after it
    if not reg:
        return ""
    return (f"Grabbed for special S00E{int(eps[0].get('episode') or 0):02d} only through its absolute number {n}; "
            f"the release is regular episode {n} (S{int(reg[0]['seasonNumber']):02d}E{int(reg[0]['episodeNumber']):02d} has that number too)")


def continuation_special(rel, eps, series_id):
    """A release numbered past the season's last episode grabbed for the matching special: episode N+k of a season
    with N episodes is TVDB's S00E0k ('Momentary Lily - 14' for S00E01 when S01 has 13; 'Code Realize - 13 (Special)';
    a Blu-ray 'S01E13' of a 12-episode season). -> True when that is exactly the case."""
    if not eps or len(eps) != 1 or int(eps[0].get("season") or 0) != 0 or not series_id:
        return False
    p = parser.parse_anime_filename(rel or "")
    rel_ep = p.get("episode")
    if rel_ep is None:
        return False
    try:
        all_eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=30) or []
    except Exception:
        return False
    rel_season = p.get("season") or 1
    # only past the show's LAST season: Moriarty's S01 has 11 episodes but S02 goes on with 12-24, so a release
    # '- 12' there is a regular episode, not OVA 1
    if any(int(e.get("seasonNumber") or 0) > int(rel_season) for e in all_eps):
        return False
    n = max((int(e["episodeNumber"]) for e in all_eps if int(e.get("seasonNumber") or 0) == int(rel_season)), default=0)
    k = int(eps[0].get("episode") or 0)
    return bool(n and k and int(rel_ep) == n + k)


def _primary_xrefs(eps):
    """A file's own episode links. When a file is linked to its episode in full AND to a fraction of another
    (Psycho-Pass S00E16 is 100% 'Ziggurat Capture (Part 1)' and 33% of the 'First Inspector' complete movie; LOGH
    Die Neue These S03E02 is its episode plus 25% of 'Movie 1'), the partial links only say it is also a part of that
    compilation: they are not what the file is, so they are left out of wrong-episode and duplicate checks."""
    eps = [e for e in eps or [] if e]
    def size(e):
        p = e.get("Percentage")
        try:
            return int(p.get("Size")) if isinstance(p, dict) and p.get("Size") is not None else 100
        except Exception:
            return 100
    full = [e for e in eps if size(e) >= 100]
    return full if full and len(full) < len(eps) else eps


def _hunter_grabbed(row):
    """True when the file of an Arr Guard finding came from a download (a grab), never from your own library folder:
    the import record proves it. Hunter grabs are renamed and fall out of hunt_log, so the import record decides."""
    try:
        return bool(row.get("arr_file_id")) and downloaded_file(row.get("arr_type") or "sonarr", int(row["arr_file_id"]))
    except Exception:
        return False


def hunter_original_title(rel):
    """The name a release really has when the Hunter sent it to Sonarr under a cleaned-up one so Sonarr could number
    it: '[Moxie] Overlord - S00E10 - BD Remux 1080p FLAC) [AB980564]' is '[Moxie] Overlord Movie 1 - The Undead King
    (BD Remux 1080p FLAC) [AB980564]'. Judged by the cleaned name, the AI saw 'S00E10' and no film title and
    called a correct grab wrong. -> the original name, or rel unchanged"""
    rel = (rel or "").strip()
    if not rel:
        return rel
    try:
        with db.db_conn() as c:
            r = c.execute("SELECT pushed_title FROM hunt_log WHERE pushed_title LIKE ? AND pushed_title LIKE ? ORDER BY pushed_at DESC LIMIT 1",
                          (rel.replace("%", "") + "%", "%(released as: %")).fetchone()
        if r:
            m = re.search(r"\(released as: (.+)\)\s*$", r["pushed_title"] or "")
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return rel


def scan_arr_queues():
    """Stage 1 Queue Sweep: bad pre-rename grabs + stuck 'Manual Interaction Required' queue items."""
    auto_bl = db.get_setting("auto_blocklist_arr", "false").lower() == "true"
    active_keys = set()
    flagged, blocklisted, stuck_cnt = 0, 0, 0
    read_ok = set()   # queues read to the end: only their alerts can be called stale

    for arr_type in ("sonarr", "radarr"):
        if (arr_type == "sonarr" and not (config.ANIME_SONARR_URL and config.ANIME_SONARR_KEY)) or (arr_type == "radarr" and not (config.ANIME_RADARR_URL and config.ANIME_RADARR_KEY)):
            continue
        try:
            qpath = "/api/v3/queue?pageSize=1000&includeSeries=true&includeEpisode=true" if arr_type == "sonarr" else "/api/v3/queue?pageSize=1000&includeMovie=true&includeUnknownMovieItems=true"
            q = http_pool.arr_req(arr_type, "GET", qpath, timeout=20)
            recs = q.get("records", []) if isinstance(q, dict) else (q or [])
            by_dl = {}
            for r in recs:
                by_dl.setdefault(str(r.get("downloadId") or r.get("id")), []).append(r)

            for _, group in by_dl.items():
                r0 = group[0]
                rel = hunter_original_title(r0.get("title") or "")
                dl_id = str(r0.get("downloadId") or "")
                tstate = str(r0.get("trackedDownloadState") or "").lower()
                tstat = str(r0.get("trackedDownloadStatus") or "").lower()
                smsgs = [m.get("title") or "" for m in (r0.get("statusMessages") or []) if m.get("title")]

                if arr_type == "sonarr":
                    parent = r0.get("series") or {}
                    title = parent.get("title") or "Sonarr Download"
                    eps = [{"season": (g.get("episode") or {}).get("seasonNumber"), "episode": (g.get("episode") or {}).get("episodeNumber"), "absolute": (g.get("episode") or {}).get("absoluteEpisodeNumber"), "title": (g.get("episode") or {}).get("title"), "air_date": (g.get("episode") or {}).get("airDate") or (str((g.get("episode") or {}).get("airDateUtc") or "")[:10] or None)} for g in group if g.get("episode")]
                    sev, rsn = evaluate_grab_rules("sonarr", rel, title, target_year=parent.get("year"), target_ids={"tvdb_id": parent.get("tvdbId"), "tmdb_id": parent.get("tmdbId"), "imdb_id": parent.get("imdbId")}, episodes=eps) if parent and rel else ("", "")
                    if not sev and parent and rel:
                        sc = release_season_conflict(rel, eps, [int(x.get("seasonNumber") or 0) for x in parent.get("seasons") or []])
                        if sc:
                            # 'Hunter x Hunter: Greed Island  Season 1' is that show's season 3 under its own title: the
                            # 'Season 1' counts within that title (a finished, right pack was thrown away for it)
                            from . import hunter as _h
                            if {_h._own_title_season(rel, parent)} == {int(e.get("season") or 0) for e in eps}:
                                sc = ""
                        if sc:
                            sev, rsn = "blatant", sc
                    if not sev and parent and rel:
                        ab = special_by_shared_absolute(rel, eps, parent.get("id"))
                        if ab:
                            sev, rsn = "blatant", ab
                    cont_special = bool(parent and rel and continuation_special(rel, eps, parent.get("id")))
                    if cont_special and sev and "Specials/Season mismatch" in (rsn or ""):
                        sev, rsn = "", ""   # episode N+1 of an N-episode season is this special: not a mismatch
                    ep_lbls = [f"S{int(e['season']):02d}E{int(e['episode']):02d}" for e in eps[:4] if e.get("season") is not None and e.get("episode") is not None]
                    tlbl = ", ".join(ep_lbls) + (f" (+{len(eps)-4} more)" if len(eps) > 4 else "") if ep_lbls else title
                else:
                    parent = r0.get("movie") or {}
                    if not parent and r0.get("downloadId"):
                        from . import hunter as _h
                        parent = _h.radarr_grab_movie(r0["downloadId"]) or {}
                    title = parent.get("title") or "Radarr Download"
                    sev, rsn = evaluate_grab_rules("radarr", rel, title, target_year=parent.get("year"), target_ids={"tmdb_id": parent.get("tmdbId"), "imdb_id": parent.get("imdbId")}, movie_meta=parent) if parent and rel else ("", "")
                    tlbl = f"{title} ({parent.get('year') or '?'})"

                own_title = False
                if not sev and arr_type == "sonarr" and parent and rel and eps:
                    from . import hunter as _h
                    own_title = {_h._own_title_season(rel, parent)} == {int(e.get("season") or 0) for e in eps}
                if arr_type == "sonarr" and _own_name_grab(r0.get("title"), dl_id):
                    sev, own_title = "", True
                if not sev and parent and rel and not own_title and not (arr_type == "sonarr" and cont_special):
                    seasons = None
                    if arr_type == "sonarr" and parent.get("id"):
                        try:
                            from . import hunter as _h
                            seasons = _h._season_overview(dict(parent))
                        except Exception:
                            seasons = None
                    sev, rsn = llm_agent.verify_suspicious_queue_grab(arr_type, rel, title, target_year=parent.get("year"), tlbl=tlbl,
                                                                      episodes=eps if arr_type == "sonarr" else None, seasons=seasons,
                                                                      known=lambda parent=parent: _known_names(arr_type, parent))

                if sev:
                    akey = f"grab:{arr_type}:{dl_id or parser.norm_title(rel)[:60]}"
                    active_keys.add(akey)
                    was_new = upsert_arr_audit(akey, "pre_rename", arr_type, sev, title, tlbl, rel, rsn, queue_id=int(r0["id"]), download_id=dl_id)
                    if was_new:
                        flagged += 1
                    if was_new and auto_bl and sev == "blatant":
                        try:
                            # A special reached only through a shared absolute number: every release with that number
                            # collides again (Honey and Clover S00E01 re-grabbed 'Clover II - 12' from another indexer at
                            # once), so no automatic re-search; the Hunter looks for the special by its own title.
                            blocklist_arr_queue_item(arr_type, queue_id=int(r0["id"]), audit_key=akey,
                                                     skip_redownload=_no_research(rsn))
                            blocklisted += 1
                        except Exception as ex:
                            print(f"[WARN] Queue auto-blocklist failed ({arr_type} #{r0['id']}): {ex}")
                elif dl_id and (tstate in ("importblocked", "importpending") or (tstat == "warning" and smsgs)):
                    # Stuck 'Manual Interaction Required' queue item -> offer Smart Import rescue!
                    skey = f"stuck:{arr_type}:{dl_id}"
                    active_keys.add(skey)
                    s_rsn = " | ".join(smsgs[:2]) or f"Queue state: {tstate or tstat}"
                    if upsert_arr_audit(skey, "stuck_queue", arr_type, "warn", title, tlbl, rel, f"Manual Import Required: {s_rsn}", queue_id=int(r0["id"]), download_id=dl_id, arr_file_id=parent.get("id")):
                        stuck_cnt += 1
            read_ok.add(arr_type)
        except Exception as e:
            print(f"[WARN] {arr_type} queue scan failed: {e}")

    with db.db_conn() as c:
        open_q = c.execute("SELECT audit_key, arr_type FROM arr_audits WHERE stage IN ('pre_rename','stuck_queue') AND status='open' AND updated_at < datetime('now', '-60 seconds')").fetchall()
        stale = [(r["audit_key"],) for r in open_q if r["audit_key"] not in active_keys and r["arr_type"] in read_ok]
        if stale:
            c.executemany("DELETE FROM arr_audits WHERE audit_key=?", stale)
    return flagged, blocklisted, stuck_cnt


def rescue_stuck_queue_item(audit_key):
    """Smart-import a stuck Sonarr/Radarr download using /api/v3/manualimport + Anitomy-style parser (preserves hardlinks)."""
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (audit_key,)).fetchone()
    if not r:
        raise RuntimeError("Stuck queue item not found")
    arr_type, dl_id, parent_id = r["arr_type"], r["download_id"], r["arr_file_id"]
    if not dl_id:
        raise RuntimeError("No downloadId recorded on stuck item")

    if arr_type == "sonarr":
        qs = urllib.parse.urlencode({"downloadId": dl_id, **({"seriesId": int(parent_id)} if parent_id else {})})
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?{qs}", timeout=25) or []
        if not items:
            raise RuntimeError("Sonarr returned 0 files for manualimport (may already be imported/removed)")
        sid = parent_id or ((items[0].get("series") or {}).get("id"))
        if not sid:
            raise RuntimeError("Could not determine Sonarr seriesId for stuck download")
        all_eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(sid)}", timeout=20) or []
        by_se = {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)): int(e["id"]) for e in all_eps}
        has_file = {int(e["id"]) for e in all_eps if e.get("hasFile")}
        # the episodes Sonarr grabbed this download for: a file is only ever imported to those (an 'S00E01' TV special
        # read as S01E01 replaced the real episode 1 once)
        try:
            qrec = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=30) or {}
            grabbed = {int(x["episodeId"]) for x in qrec.get("records") or [] if x.get("downloadId") == dl_id and x.get("episodeId")}
        except Exception:
            grabbed = set()
        by_abs = {int(e["absoluteEpisodeNumber"]): int(e["id"]) for e in all_eps if e.get("absoluteEpisodeNumber")}

        files_payload = []
        for it in items:
            p = it.get("path") or ""
            if not p:
                continue
            bn = os.path.basename(p.replace("\\", "/"))
            parsed = parser.parse_anime_filename(bn)
            if parsed["is_junk"]:
                continue
            ep_ids = [int(e["id"]) for e in (it.get("episodes") or []) if e.get("id")]
            if not ep_ids:
                if parsed["season"] is not None and parsed["episode"] is not None and (parsed["season"], parsed["episode"]) in by_se:
                    ep_ids = [by_se[(parsed["season"], parsed["episode"])]]
                elif parsed["episode"] is not None:
                    if parsed["episode"] in by_abs:
                        ep_ids = [by_abs[parsed["episode"]]]
                    elif (1, parsed["episode"]) in by_se:
                        ep_ids = [by_se[(1, parsed["episode"])]]
            if not ep_ids:
                continue
            rel_s0 = parsed["season"] == 0 or re.search(r"(?i)\bS00E\d", bn) is not None
            if rel_s0 and any(int(e.get("seasonNumber") or 0) > 0 for e in all_eps if int(e["id"]) in ep_ids):
                continue   # the file names a special, Sonarr's reading put it on a regular episode
            if grabbed and not set(ep_ids) <= grabbed:
                continue   # never onto an episode this download wasn't grabbed for
            if not grabbed and set(ep_ids) & has_file:
                continue   # unknown grab: never over an episode that already has its file
            files_payload.append({
                "path": p, "seriesId": int(sid), "episodeIds": ep_ids,
                "quality": it.get("quality"), "languages": it.get("languages") or [],
                "releaseGroup": it.get("releaseGroup") or parsed["group"] or "",
                "downloadId": dl_id,
            })
        if not files_payload:
            raise RuntimeError("Could not confidently map any files in this stuck download — use Sonarr Manual Import")
        arrs.manual_import("sonarr", files_payload)
    else:
        qs = urllib.parse.urlencode({"downloadId": dl_id, **({"movieId": int(parent_id)} if parent_id else {})})
        items = http_pool.arr_req("radarr", "GET", f"/api/v3/manualimport?{qs}", timeout=25) or []
        if not items:
            raise RuntimeError("Radarr returned 0 files for manualimport")
        mid = parent_id or ((items[0].get("movie") or {}).get("id"))
        if not mid:
            raise RuntimeError("Could not determine Radarr movieId")
        files_payload = []
        for it in items:
            p = it.get("path") or ""
            if not p or parser.parse_anime_filename(p)["is_junk"]:
                continue
            files_payload.append({
                "path": p, "movieId": int(mid), "quality": it.get("quality"),
                "languages": it.get("languages") or [], "releaseGroup": it.get("releaseGroup") or "",
                "downloadId": dl_id,
            })
        if not files_payload:
            raise RuntimeError("No valid movie files found in stuck download")
        arrs.manual_import("radarr", files_payload)

    with db.db_conn() as c:
        c.execute("UPDATE arr_audits SET status='rescued', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (audit_key,))
    msg = f"Queued Smart Import ({len(files_payload)} file(s)) in {arr_type} for {r['title']}!"
    config.diag_log("RESCUE", msg)
    return msg


# ==============================================================================
# STAGE 2: ALL-LOCATIONS SHOKO ED2K <-> *ARR AUDIT (ANIBRIDGE + OVERRIDES + RUNTIME)
# ==============================================================================

def _ignored_audit_titles():
    return {ov["title"].lower() for ov in db.list_overrides() if ov["rule_type"] == "ignore_audit" and ov.get("title")}


def _audit_single_shoko_file_vs_arr(shoko_file, arr_idx, mapping_idx, cache, ignored_titles=None):
    locs = shoko_file.get("Locations") or []
    hits = []
    all_names = [os.path.basename((l.get("RelativePath") or l.get("AbsolutePath") or "").replace("\\", "/")) for l in locs]
    for idx, loc in enumerate(locs):
        rel_path = loc.get("RelativePath") or loc.get("AbsolutePath") or ""
        if not rel_path:
            continue
        others = [n for j, n in enumerate(all_names) if j != idx and n]
        h = _audit_one_shoko_loc(shoko_file, rel_path, others, arr_idx, mapping_idx, cache, ignored_titles or set())
        if h:
            hits.append(h)
    return hits


def _only_show_words(a, b, show_titles):
    """Two episode titles have nothing in common but the show's own name: 'Saiki Kusuo no Sainan ONA' (2013) and 'Reawakening
    Saiki Kusuo' (2019) passed for the same episode, so the wrong file was never noticed. -> bool"""
    split = lambda t: {w for w in parser.norm_title(t or "").split() if len(w) >= 3}
    shared = split(a) & split(b)
    return bool(shared) and split(a) != split(b) and shared <= set().union(*[split(t) for t in show_titles])


def _audit_one_shoko_loc(shoko_file, rel_path, dup_other_names, arr_idx, mapping_idx, cache, ignored_titles):
    fid = int(shoko_file["ID"])
    filename = os.path.basename(rel_path.replace("\\", "/"))
    sids_list = shoko_file.get("SeriesIDs") or []
    if not sids_list:
        return None

    anidb_entries = []
    for sblk in sids_list:
        s_meta = sblk.get("SeriesID") or {}
        for ep in _primary_xrefs(sblk.get("EpisodeIDs")):
            if str(ep.get("Source") or "").lower() == "anidb":
                anidb_entries.append((s_meta, ep))
    if not anidb_entries:
        return None

    path_ids = parser.extract_path_ids(rel_path)
    arr_hint = arr_idx.lookup(rel_path, filename, path_ids)
    if not arr_hint or arr_hint.get("arr") == "path_tags":
        return None
    if (arr_hint.get("title") or "").lower() in ignored_titles:
        return None

    arr_type = "radarr" if arr_hint.get("media_type") == "movie" else "sonarr"
    arr_file_id = arr_hint.get("arr_file_id")
    if not arr_file_id:
        return None

    s_meta, ep_meta = anidb_entries[0]
    shoko_sid, shoko_aid = s_meta.get("ID"), s_meta.get("AniDB")
    shoko_tmdb = s_meta.get("TMDB") or {}
    shoko_tmdb_movies = [int(x) for x in (shoko_tmdb.get("Movie") or []) if str(x).isdigit()]
    shoko_tmdb_shows = [int(x) for x in (shoko_tmdb.get("Show") or []) if str(x).isdigit()]
    shoko_eid = ep_meta.get("ID")

    shoko_series_name = f"AniDB #{shoko_aid}"
    shoko_ep = None
    if shoko_sid:
        try:
            eps = clients.shoko_list_episodes(int(shoko_sid), cache=cache)
            shoko_ep = next((e for e in eps if e["episode_id"] == int(shoko_eid)), None)
            shoko_series_name = cache.get_or_set(("shoko_series_name", int(shoko_sid)), lambda: (http_pool.shoko_req("GET", f"/api/v3/Series/{int(shoko_sid)}", timeout=10).get("Name") or f"Series #{shoko_sid}"))
        except Exception:
            pass

    reasons = []
    severity = "warn"
    expected_tvdb_slots = []

    if arr_type == "radarr":
        arr_tmdb = arr_hint.get("tmdb_id")
        radarr_titles = [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or [])
        ep_title_ok = bool(shoko_ep) and evidence.meaningful_title(shoko_ep.get("title")) and any(parser.titles_genuinely_match(shoko_ep.get("title"), t) for t in radarr_titles if t)
        if not ep_title_ok and shoko_series_name and shoko_ep:
            # TMDB has some films twice ('Gunbuster: The Movie', 95 min, 2006): the same whole title and year is the same film
            sy, my = str(shoko_ep.get("air_date") or "")[:4], int(arr_hint.get("year") or 0)
            ep_title_ok = sy.isdigit() and abs(int(sy) - my) <= 1 and len(parser.norm_title(shoko_series_name)) >= 8 \
                and parser.norm_title(shoko_series_name) in {parser.norm_title(t) for t in radarr_titles if t}
        if arr_tmdb and shoko_tmdb_movies and int(arr_tmdb) not in shoko_tmdb_movies and not ep_title_ok:
            if mapping_idx.anidb_matches_external(shoko_aid, tmdb_id=arr_tmdb, imdb_id=arr_hint.get("imdb_id")) is not True:
                severity = "blatant"
                reasons.append(f"Shoko ED2K matched '{shoko_series_name}' (TMDB {shoko_tmdb_movies}), NOT Radarr movie TMDB #{arr_tmdb}")
        if shoko_ep and shoko_ep["type"] in ("Credits", "Trailer", "Parody"):
            severity = "blatant"
            reasons.append(f"Shoko ED2K says this is a {shoko_ep['type']} ('{shoko_ep['title']}'), not the main movie")
    else:
        arr_tmdb, arr_tvdb = arr_hint.get("tmdb_id"), arr_hint.get("tvdb_id")
        # a special TVDB files under the main show that AniDB/TMDB keep as their own entry ('Mini Link Click S2' is Link
        # Click S00E28 'The Hour Hand Flees'): the slot's title is the hash's episode title, so it is in the right place
        same_special = bool(shoko_ep) and any(
            int(a.get("season") or 0) == 0 and evidence.meaningful_title(shoko_ep.get("title"))
            and parser.titles_genuinely_match(shoko_ep.get("title"), a.get("title") or "") for a in (arr_hint.get("episodes") or []))
        # Getter Robo's season 2 is 'Getter Robo G', a show of its own for AniDB and TMDB: 15 right files were to be deleted
        own_season = _own_season(arr_tvdb, shoko_aid)
        if (arr_tmdb and shoko_tmdb_shows and int(arr_tmdb) not in shoko_tmdb_shows and not own_season and not _tvdb_folded(shoko_ep, shoko_series_name, arr_hint)
                and not same_special):
            if mapping_idx.anidb_matches_external(shoko_aid, tvdb_id=arr_tvdb, tmdb_id=arr_tmdb, imdb_id=arr_hint.get("imdb_id")) is not True:
                severity = "blatant"
                reasons.append(f"Shoko ED2K matched '{shoko_series_name}' (TMDB {shoko_tmdb_shows}), NOT Sonarr show TMDB #{arr_tmdb}")

        arr_eps = arr_hint.get("episodes") or []
        if len(arr_eps) == 1 and shoko_ep:
            aep = arr_eps[0]
            s_arr, e_arr = int(aep.get("season") or 0), int(aep.get("episode") or 0)
            # Check AniBridge exact reverse mapping (eliminates false positives on split-cours & known date shifts!)
            ab_matches = mapping_idx.resolve_anidb_to_tvdb(shoko_aid, shoko_ep["type"], shoko_ep.get("number"), tvdb_id=arr_tvdb)
            if own_season and shoko_ep["type"] == "Episode" and shoko_ep.get("number"):
                ab_matches = [(None, own_season, [int(shoko_ep["number"])])]
            for _, ab_s, ab_eps in ab_matches:
                for ab_e in ab_eps:
                    expected_tvdb_slots.append((ab_s, ab_e))
            ab_exact_ok = (s_arr, e_arr) in expected_tvdb_slots

            if s_arr > 0 and shoko_ep["type"] in ("Credits", "Trailer", "Parody"):
                severity = "blatant"
                reasons.append(f"Shoko ED2K says this is {shoko_ep['type']} {shoko_ep['number']} ('{shoko_ep['title']}'), but Sonarr filed it in S{s_arr:02d}E{e_arr:02d}")
            elif not ab_exact_ok:
                arr_dt = parser.parse_date(aep.get("air_date"))
                shoko_dt = parser.parse_date(shoko_ep.get("air_date"))
                today = datetime.date.today()
                _sh_t_norm = parser.norm_title(shoko_ep.get("title"))
                _s00_standalone = (s_arr == 0 and (_sh_t_norm in ("music video", "complete movie", "ova", "oad", "tv special", "movie", "special", "episode 1", "episode s1") or bool(re.match(r"^(ova|oad|movie|special|episode|music\s+video)\s*\d*$", _sh_t_norm))))
                title_same = parser.titles_genuinely_match(aep.get("title"), shoko_ep.get("title")) or (_s00_standalone and parser.titles_genuinely_match(aep.get("title"), shoko_series_name))
                if (title_same and s_arr == 0 and expected_tvdb_slots and arr_dt and shoko_dt and abs((arr_dt - shoko_dt).days) > 180
                        and _only_show_words(aep.get("title"), shoko_ep.get("title"), [arr_hint.get("title")] + list(arr_hint.get("alt_titles") or []))):
                    title_same = False
                ep_num_same = shoko_ep.get("number") in (e_arr, aep.get("absolute"), aep.get("scene_episode"), aep.get("scene_absolute"))
                if shoko_dt and arr_dt:
                    gap = abs((arr_dt - shoko_dt).days)
                    if arr_dt > today + datetime.timedelta(days=14) and shoko_dt <= today and not title_same:
                        severity = "blatant"
                        reasons.append(f"Shoko ED2K already aired {shoko_dt.isoformat()} ({shoko_ep['type']} {shoko_ep['number']} - {shoko_ep['title']}), but Sonarr filed it in future slot {arr_dt.isoformat()} (S{s_arr:02d}E{e_arr:02d} — {gap}d gap!)")
                    elif not title_same:
                        better = None
                        if (gap > 30 and ep_num_same and gap <= 180 and not expected_tvdb_slots and arr_hint.get("sonarr_series_id")
                                and arr_idx.sonarr_ep_cache.get(arr_hint["sonarr_series_id"])):
                            # same episode number, dates apart (a premiere screening vs the release, a translated title):
                            # only wrong when another slot of the show fits the file better
                            better = arr_idx.find_matching_sonarr_slot(arr_hint["sonarr_series_id"], shoko_ep, expected_tvdb_slots=[]) or {}
                            if (int(better.get("seasonNumber") or -1), int(better.get("episodeNumber") or -1)) in ((s_arr, e_arr), (-1, -1)):
                                reasons.append(f"Shoko ED2K ({shoko_dt.isoformat()}, {shoko_ep['type']} {shoko_ep['number']} '{shoko_ep['title']}') is dated {gap}d from Sonarr "
                                               f"S{s_arr:02d}E{e_arr:02d} ({arr_dt.isoformat()}, '{aep.get('title')}'), but the episode number agrees and no other slot fits better")
                                better = "same"
                        if better == "same":
                            pass
                        elif gap > 30 and (not ep_num_same or s_arr > 1 or gap > 180 or bool(expected_tvdb_slots)):
                            severity = "blatant"
                            reasons.append(f"Shoko ED2K aired {shoko_dt.isoformat()} ({shoko_ep['type']} {shoko_ep['number']} - {shoko_ep['title']}), but Sonarr filed it under {arr_dt.isoformat()} (S{s_arr:02d}E{e_arr:02d} '{aep.get('title')}' — {gap}d gap)")
                        elif gap >= 5 and not ep_num_same and not (arr_dt > today and (arr_dt - today).days <= 21):
                            reasons.append(f"Shoko ED2K ({shoko_dt.isoformat()}, {shoko_ep['type']} {shoko_ep['number']} '{shoko_ep['title']}') disagrees with Sonarr S{s_arr:02d}E{e_arr:02d} ({arr_dt.isoformat()}, '{aep.get('title')}')")
                elif shoko_dt and shoko_dt < (today - datetime.timedelta(days=14)) and not arr_dt and parser.norm_title(aep.get("title")) in ("", "tba", "tbd"):
                    severity = "blatant"
                    reasons.append(f"Shoko ED2K says episode already aired {shoko_dt.isoformat()} ('{shoko_ep['title']}'), but Sonarr filed it in undated TBA slot S{s_arr:02d}E{e_arr:02d}")
                if not reasons and not title_same and s_arr == 0 and shoko_ep["type"] == "Special" and shoko_dt:
                    # specials weeks apart with the same number: One-Punch Man S00E01 'Road to Hero' held 'The Shadow That
                    # Snuck Up Too Close', which is S00E02 by title and air date, while S00E02 was being searched for
                    own = [e for e in (arr_idx.sonarr_ep_cache.get(arr_hint.get("sonarr_series_id")) or {}).get("all_eps") or []
                           if int(e.get("seasonNumber") or 0) == 0 and int(e.get("episodeNumber") or 0) != e_arr
                           and evidence.meaningful_title(shoko_ep.get("title")) and evidence.meaningful_title(aep.get("title"))
                           and parser.titles_genuinely_match(e.get("title") or "", shoko_ep.get("title"))
                           and parser.parse_date(e.get("airDate")) and abs((parser.parse_date(e.get("airDate")) - shoko_dt).days) <= 2]
                    if len(own) == 1 and not (arr_dt and abs((arr_dt - shoko_dt).days) <= 2):
                        severity = "blatant"
                        reasons.append(f"Shoko ED2K says this is '{shoko_ep['title']}' ({shoko_dt.isoformat()}), the exact title and air date of another special, "
                                       f"but Sonarr filed it as S{s_arr:02d}E{e_arr:02d} '{aep.get('title')}'")
                if not reasons and expected_tvdb_slots and not title_same:
                    arr_nt, shoko_nt = parser.norm_title(aep.get("title")), parser.norm_title(shoko_ep.get("title"))
                    same_air_dt = bool(shoko_dt and arr_dt and abs((arr_dt - shoko_dt).days) <= 2)
                    ep_in_title = bool(shoko_ep.get("number") and re.search(rf"\beps?\.?\s*0*{int(shoko_ep['number'])}\b", aep.get("title") or "", re.I))
                    if not same_air_dt and not ep_in_title and arr_nt not in ("", "tba", "tbd") and shoko_nt and not parser._RE_GENERIC_EP.match(shoko_nt) and not re.match(r"^(volume|vol|part|complete\s+movie|web)\s*\d*$", shoko_nt):
                        es0, ee0 = expected_tvdb_slots[0]
                        s00_ok = True
                        if es0 == 0 and arr_hint.get("sonarr_series_id"):
                            # TVDB S00 numbering often drifts from AniBridge; require target title or air-date corroboration
                            tgt_ep = arr_idx.find_matching_sonarr_slot(arr_hint["sonarr_series_id"], shoko_ep, expected_tvdb_slots=[(es0, ee0)])
                            s00_ok = False
                            if tgt_ep and int(tgt_ep.get("seasonNumber") or 0) == 0 and int(tgt_ep.get("episodeNumber") or 0) == ee0:
                                t_dt = parser.parse_date(tgt_ep.get("airDate"))
                                t_same = parser.titles_genuinely_match(tgt_ep.get("title"), shoko_ep.get("title"))
                                d_same = bool(shoko_dt and t_dt and abs((t_dt - shoko_dt).days) <= 7)
                                s00_ok = t_same or d_same
                        if s00_ok:
                            if s_arr > 0 and es0 > 0:
                                severity = "blatant"
                            reasons.append(f"Shoko ED2K ({shoko_ep['type']} {shoko_ep['number']} '{shoko_ep['title']}') maps via AniBridge to S{es0:02d}E{ee0:02d}, disagreeing with Sonarr S{s_arr:02d}E{e_arr:02d} ('{aep.get('title')}')")

    if reasons and shoko_ep and str(shoko_ep.get("type") or "").lower() in ("credits", "trailer", "parody"):
        reasons.append(f"The file is an {'opening/ending video' if str(shoko_ep.get('type')).lower() == 'credits' else str(shoko_ep.get('type')).lower()} "
                       f"('{shoko_ep.get('title')}'), not an episode: no slot should hold it")
    elif reasons and arr_type == "sonarr" and shoko_ep and arr_hint.get("sonarr_series_id"):
        real_slot = arr_idx.find_matching_sonarr_slot(arr_hint["sonarr_series_id"], shoko_ep, expected_tvdb_slots=expected_tvdb_slots)
        aep0 = (arr_hint.get("episodes") or [{}])[0]
        if real_slot and (real_slot.get("seasonNumber") != aep0.get("season") or real_slot.get("episodeNumber") != aep0.get("episode")):
            reasons.append(f"Actually belongs in Sonarr S{int(real_slot.get('seasonNumber') or 0):02d}E{int(real_slot.get('episodeNumber') or 0):02d} ('{real_slot.get('title')}', {real_slot.get('airDate') or '?'})")

    if reasons and arr_type == "sonarr" and arr_hint.get("sonarr_series_id"):
        order = clients.sonarr_series_orders().get(int(arr_hint["sonarr_series_id"]))
        if order:
            severity = "warn"
            reasons.append(f"Note: Sonarr uses the '{order}' episode order for this show; AniDB/AniBridge follow TVDB's default order, so slot differences may be expected")

    if reasons and severity != "blatant" and arr_type == "sonarr" and names_its_slot(
            arr_hint.get("original_file_path") or arr_hint.get("torrent_name") or "", (arr_hint.get("episodes") or [{}])[0],
            (arr_idx.sonarr_ep_cache.get(arr_hint.get("sonarr_series_id")) or {}).get("all_eps") or []):
        return None

    if not reasons:
        return None

    orig_snip = arr_hint.get("original_file_path") or arr_hint.get("torrent_name") or filename
    if arr_type == "radarr":
        target_lbl = f"{arr_hint.get('title')} ({arr_hint.get('year') or '?'}) — {filename}"
    else:
        aep = (arr_hint.get("episodes") or [{}])[0]
        target_lbl = f"S{int(aep.get('season') or 0):02d}E{int(aep.get('episode') or 0):02d} (abs {aep.get('absolute')}) - {aep.get('title') or 'TBA'} [{aep.get('air_date') or 'no date'}]"
    ep_lbl = f"{shoko_ep['type']} {shoko_ep['number']} - {shoko_ep['title']} [{shoko_ep['air_date']}]" if shoko_ep else f"Ep#{shoko_eid}"
    actual_lbl = f"Shoko ED2K: {shoko_series_name} (AniDB #{shoko_aid}) | {ep_lbl} || Pre-import: {orig_snip}"
    full_rsn = "; ".join(reasons) + (f" [Exact ED2K duplicate of: {dup_other_names[0][:75]}]" if dup_other_names else "")

    return {
        "audit_key": f"hash:{arr_type}:{arr_file_id}",
        "stage": "post_hash", "arr_type": arr_type, "severity": severity,
        "title": arr_hint.get("title") or filename,
        "target_label": target_lbl, "actual_label": actual_lbl,
        "reason": full_rsn, "arr_file_id": int(arr_file_id), "shoko_file_id": fid,
    }


# ==============================================================================
# ATOMIC LOSSLESS REMAPPER
# ==============================================================================

def _mkdirs(path):
    """makedirs whose new folders belong to the media user (Unraid nobody:users): this app runs as root, and a root-owned
    season folder would stop Sonarr importing into it later."""
    missing = []
    p = path
    while p and not os.path.isdir(p):
        missing.append(p)
        p = os.path.dirname(p)
    os.makedirs(path, exist_ok=True)
    for d in reversed(missing):
        try:
            os.chown(d, int(os.environ.get("PUID", 99)), int(os.environ.get("PGID", 100)))
        except Exception:
            pass


def _remap_build_name(src_base, series_title, dst_s, dst_e):
    stem, ext = os.path.splitext(src_base)
    if _RE_SE_STRIP.search(stem):
        new_stem = _RE_SE_STRIP.sub(f"S{dst_s:02d}E{dst_e:02d} ", stem, count=1)
        new_stem = re.sub(r"\s+", " ", new_stem).strip(" -.")
    else:
        safe_t = re.sub(r'[\\/:*?"<>|]+', "", series_title).strip()
        new_stem = f"{safe_t} - S{dst_s:02d}E{dst_e:02d}"
    return new_stem + ext


def _remap_find_sidecars(video_path):
    d = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0]
    out = []
    if not os.path.isdir(d):
        return out
    for fn in os.listdir(d):
        p = os.path.join(d, fn)
        if p != video_path and os.path.isfile(p) and fn.startswith(stem + "."):
            out.append((p, fn[len(stem):]))
    return out


def _remap_resolve_from_fields(s_aid, s_type, s_num, s_title, s_air, eps, tvdb_id=None):
    # 1. Exact AniBridge slot if unique and present in Sonarr
    if s_aid and tvdb_id:
        ab_slots = []
        for _, ab_s, ab_es in mappings.MAPPINGS.resolve_anidb_to_tvdb(int(s_aid), s_type, int(s_num), tvdb_id=int(tvdb_id)):
            for ae in ab_es:
                ab_slots.append((int(ab_s), int(ae)))
        valid_ab = [sl for sl in ab_slots if any(int(ep.get("seasonNumber") or 0) == sl[0] and int(ep.get("episodeNumber") or 0) == sl[1] for ep in eps)]
        if len(valid_ab) == 1:
            ab_s0, ab_e0 = valid_ab[0]
            if ab_s0 > 0:
                return valid_ab[0]
            tgt = next((ep for ep in eps if int(ep.get("seasonNumber") or 0) == 0 and int(ep.get("episodeNumber") or 0) == ab_e0), None)
            if tgt:
                t_dt, s_dt0 = parser.parse_date(tgt.get("airDate")), parser.parse_date(s_air)
                if parser.titles_genuinely_match(tgt.get("title"), s_title) or (t_dt and s_dt0 and abs((t_dt - s_dt0).days) <= 7):
                    return valid_ab[0]
    s_dt = parser.parse_date(s_air)
    is_sp = (s_type or "").lower() != "episode"
    best_ep, best_sc = None, 59
    for ep in eps:
        sc = 0
        ep_dt = parser.parse_date(ep.get("airDate"))
        if s_dt and ep_dt:
            gap = abs((ep_dt - s_dt).days)
            if gap <= 2: sc += 100
            elif gap <= 8: sc += 55
            elif gap <= 35: sc += 20
            elif gap > 180: sc -= 60
        ep_t = ep.get("title") or ""
        if parser.norm_title(ep_t) and parser.norm_title(ep_t) == parser.norm_title(s_title):
            sc += 60
        elif parser.titles_genuinely_match(ep_t, s_title):
            sc += 35
        if int(s_num) in (ep.get("episodeNumber"), ep.get("absoluteEpisodeNumber"), ep.get("sceneEpisodeNumber")):
            sc += 25
        if is_sp == (int(ep.get("seasonNumber") or 0) == 0):
            sc += 10
        if sc > best_sc:
            best_sc, best_ep = sc, ep
    return (int(best_ep.get("seasonNumber") or 0), int(best_ep.get("episodeNumber") or 0)) if best_ep else None


def _remap_resolve_slot(audit_row, eps, tvdb_id=None):
    ms = _RE_SHOKO_ED2K_LBL.search(audit_row["actual_label"] or "")
    if ms:
        m_aid = re.search(r"AniDB #(\d+)", audit_row["actual_label"] or "")
        res = _remap_resolve_from_fields(int(m_aid.group(1)) if m_aid else None, ms.group(1), int(ms.group(2)), ms.group(3), ms.group(4), eps, tvdb_id=tvdb_id)
        if res:
            return res
    m = _RE_TARGET_SLOT.search(audit_row["reason"] or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def build_remap_plan(series_title):
    with db.db_conn() as c:
        audit_rows = [dict(r) for r in c.execute("SELECT * FROM arr_audits WHERE status='open' AND stage='post_hash' AND arr_type='sonarr' AND title=?", (series_title,)).fetchall()]
    if not audit_rows:
        return {"error": f"No open Sonarr audit rows found for '{series_title}'", "mount_ok": False, "plan": [], "skipped": []}
    sers = clients.sonarr_series_list()
    series = next((s for s in sers if s.get("title") == series_title), None)
    if not series:
        return {"error": f"Series '{series_title}' not found in Sonarr", "mount_ok": False, "plan": [], "skipped": []}

    sid, spath = int(series["id"]), series.get("path") or ""
    mount_ok = bool(spath and os.path.isdir(spath))
    efiles = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=20) or []
    eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=20) or []
    ef_by_id = {int(ef["id"]): ef for ef in efiles}
    eps_by_efid, slot_to_ep = {}, {}
    for ep in eps:
        slot = (int(ep.get("seasonNumber") or 0), int(ep.get("episodeNumber") or 0))
        slot_to_ep[slot] = ep
        if ep.get("episodeFileId"):
            eps_by_efid.setdefault(int(ep["episodeFileId"]), []).append(ep)

    mappings.MAPPINGS.refresh_if_needed()
    tvdb_id = series.get("tvdbId")
    candidates, skipped = [], []
    for r in audit_rows:
        dst_slot = _remap_resolve_slot(r, eps, tvdb_id=tvdb_id)
        if not dst_slot:
            skipped.append({"label": r["target_label"], "reason": "No confident target slot (use Delete, Blocklist & Search)"})
            continue
        ef_id = int(r["arr_file_id"]) if r.get("arr_file_id") else None
        ef = ef_by_id.get(ef_id) if ef_id else None
        if not ef:
            skipped.append({"label": r["target_label"], "reason": f"EpisodeFile #{ef_id} no longer exists in Sonarr"})
            continue
        src_path = ef.get("path") or os.path.join(spath, ef.get("relativePath") or "")
        if mount_ok and not os.path.exists(src_path):
            skipped.append({"label": r["target_label"], "reason": f"Missing on disk: {src_path}"})
            continue
        cur_eps = eps_by_efid.get(ef_id) or []
        if len(cur_eps) != 1:
            skipped.append({"label": r["target_label"], "reason": f"Multi-episode file ({len(cur_eps)} eps)"})
            continue
        cur_slot = (int(cur_eps[0]["seasonNumber"]), int(cur_eps[0]["episodeNumber"]))
        if cur_slot == dst_slot:
            skipped.append({"label": r["target_label"], "reason": "Already in target slot"})
            continue
        if dst_slot not in slot_to_ep:
            skipped.append({"label": r["target_label"], "reason": f"Target slot S{dst_slot[0]:02d}E{dst_slot[1]:02d} not in Sonarr"})
            continue
        candidates.append({"audit_key": r["audit_key"], "ef_id": ef_id, "src_path": src_path, "cur_slot": cur_slot, "dst_slot": dst_slot})

    # Live Shoko chain-follower: pull unflagged blocking files into the remap chain if Shoko ED2K proves they are shifted too
    cand_efids = {c["ef_id"] for c in candidates}
    checked_occ = set()
    shoko_ep_cache = clients.ScanCache()
    for _ in range(0 if any(str(r["audit_key"]).startswith("shift:") for r in audit_rows) else 180):   # shifted.py has judged every file of the season itself
        next_occ = None
        for c in candidates:
            occ = slot_to_ep[c["dst_slot"]].get("episodeFileId")
            if occ and int(occ) not in cand_efids and int(occ) not in checked_occ:
                next_occ = int(occ)
                break
        if not next_occ:
            break
        checked_occ.add(next_occ)
        ef = ef_by_id.get(next_occ)
        cur_eps = eps_by_efid.get(next_occ) or []
        if not ef or len(cur_eps) != 1:
            continue
        occ_cur = (int(cur_eps[0]["seasonNumber"]), int(cur_eps[0]["episodeNumber"]))
        occ_path = ef.get("path") or os.path.join(spath, ef.get("relativePath") or "")
        if mount_ok and not os.path.exists(occ_path):
            continue
        try:
            bn = os.path.basename(occ_path.replace("\\", "/"))
            sr = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(bn, safe='')}", timeout=10)
            lst = sr.get("List", []) if isinstance(sr, dict) else (sr or [])
            if not lst:
                continue
            full = http_pool.shoko_req("GET", f"/api/v3/File/{int(lst[0]['ID'])}?include=XRefs", timeout=10)
            s0 = next((sb for sb in (full.get("SeriesIDs") or []) if any(str(e.get("Source") or "").lower() == "anidb" for e in (sb.get("EpisodeIDs") or []))), None)
            if not s0:
                continue
            sm = s0.get("SeriesID") or {}
            ep0 = next((e for e in (s0.get("EpisodeIDs") or []) if str(e.get("Source") or "").lower() == "anidb"), None)
            if not sm.get("ID") or not ep0 or not ep0.get("ID"):
                continue
            seps = clients.shoko_list_episodes(int(sm["ID"]), cache=shoko_ep_cache)
            sep = next((x for x in seps if x["episode_id"] == int(ep0["ID"])), None)
            if not sep:
                continue
            occ_dst = _remap_resolve_from_fields(sm.get("AniDB"), sep["type"], sep["number"], sep["title"], sep.get("air_date"), eps, tvdb_id=tvdb_id)
            if occ_dst and occ_dst != occ_cur and occ_dst in slot_to_ep:
                candidates.append({"audit_key": f"hash:sonarr:{next_occ}", "ef_id": next_occ, "src_path": occ_path, "cur_slot": occ_cur, "dst_slot": occ_dst})
                cand_efids.add(next_occ)
        except Exception:
            continue

    dst_counts = {}
    for c in candidates:
        dst_counts[c["dst_slot"]] = dst_counts.get(c["dst_slot"], 0) + 1
    safe = [c for c in candidates if dst_counts[c["dst_slot"]] == 1]
    for c in candidates:
        if dst_counts[c["dst_slot"]] > 1:
            skipped.append({"label": f"S{c['cur_slot'][0]:02d}E{c['cur_slot'][1]:02d}", "reason": f"CONFLICT: multiple files map to S{c['dst_slot'][0]:02d}E{c['dst_slot'][1]:02d}"})

    changed = True
    while changed:
        changed = False
        active_efids = {c["ef_id"] for c in safe}
        nxt = []
        for c in safe:
            occ = slot_to_ep[c["dst_slot"]].get("episodeFileId")
            if occ and int(occ) not in active_efids:
                skipped.append({"label": f"S{c['cur_slot'][0]:02d}E{c['cur_slot'][1]:02d} -> S{c['dst_slot'][0]:02d}E{c['dst_slot'][1]:02d}", "reason": f"OCCUPIED by valid file #{occ} (duplicate — use Delete, Blocklist & Search)"})
                changed = True
            else:
                nxt.append(c)
        safe = nxt

    plan, seen_dst = [], set()
    moving_srcs = {c["src_path"] for c in safe}
    for c in safe:
        ds, de = c["dst_slot"]
        occ = slot_to_ep[c["dst_slot"]].get("episodeFileId")
        if occ and int(occ) in ef_by_id:
            dst_dir = os.path.dirname(ef_by_id[int(occ)]["path"])
        elif ds == c["cur_slot"][0]:
            dst_dir = os.path.dirname(c["src_path"])
        else:
            cands = [os.path.join(spath, "Specials"), os.path.join(spath, "Season 00")] if ds == 0 else [os.path.join(spath, f"Season {ds:02d}"), os.path.join(spath, f"Season {ds}")]
            dst_dir = next((d for d in cands if os.path.isdir(d)), spath)
        dst_path = os.path.join(dst_dir, _remap_build_name(os.path.basename(c["src_path"]), series_title, ds, de))
        if dst_path in seen_dst or (mount_ok and os.path.exists(dst_path) and dst_path not in moving_srcs):
            skipped.append({"label": f"S{c['cur_slot'][0]:02d}E{c['cur_slot'][1]:02d}", "reason": f"Disk collision: {os.path.basename(dst_path)}"})
            continue
        seen_dst.add(dst_path)
        plan.append({
            "audit_key": c["audit_key"], "ef_id": c["ef_id"],
            "cur": f"S{c['cur_slot'][0]:02d}E{c['cur_slot'][1]:02d}", "dst": f"S{ds:02d}E{de:02d}",
            "src_path": c["src_path"], "dst_path": dst_path,
            "src_name": os.path.basename(c["src_path"]), "dst_name": os.path.basename(dst_path),
        })

    dst_slots_set = {m["dst"] for m in plan}
    vacated, seen_vac = [], set()
    for m in plan:
        if m["cur"] not in dst_slots_set and m["cur"] not in seen_vac:
            seen_vac.add(m["cur"])
            vs, ve = int(m["cur"][1:3]), int(m["cur"][4:])
            vep = slot_to_ep.get((vs, ve))
            if vep and vep.get("id"):
                vacated.append({"slot": m["cur"], "ep_id": int(vep["id"]), "title": vep.get("title") or "TBA", "monitored": bool(vep.get("monitored"))})
    return {
        "series_id": sid, "title": series_title, "path": spath, "mount_ok": mount_ok,
        "mount_msg": "" if mount_ok else f"Folder '{spath}' not accessible — mount your library into this container (read-write) at the same path Sonarr uses.",
        "plan": plan, "skipped": skipped, "vacated": vacated,
    }


def build_all_remap_preview():
    with db.db_conn() as c:
        titles = [r["title"] for r in c.execute("SELECT DISTINCT title FROM arr_audits WHERE status='open' AND stage='post_hash' AND arr_type='sonarr' ORDER BY title").fetchall()]
    shows, tot_safe, tot_skip, mount_ok, mount_msg = [], 0, 0, True, ""
    for t in titles:
        res = build_remap_plan(t)
        if res.get("error"):
            continue
        if not res.get("mount_ok"):
            mount_ok, mount_msg = False, res.get("mount_msg") or "Mount missing"
        if res["plan"]:
            shows.append({"title": t, "safe": len(res["plan"]), "skipped": len(res["skipped"]), "vacated": [v["slot"] for v in (res.get("vacated") or [])], "sample": res["plan"][:3]})
            tot_safe += len(res["plan"])
            tot_skip += len(res["skipped"])
    return {"all": True, "mount_ok": mount_ok, "mount_msg": mount_msg, "shows": shows, "total_safe": tot_safe, "total_skipped": tot_skip}


def _slot_of(label_or_path):
    """'S01E04' (or a file name containing it) -> (1, 4); None if absent."""
    m = parser._RE_SE.search(os.path.basename(str(label_or_path or "")))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _move_all(moves, tmp_dir):
    """[(src, dst)] moved through a temp folder, all or nothing. Nothing is ever overwritten: a destination that exists
    and isn't itself being moved away stops the whole move before it starts. If any rename fails, every file goes back
    to where it was. Raises on failure."""
    srcs = {s for s, _ in moves}
    dsts = [d for _, d in moves]
    if len(set(dsts)) != len(dsts):
        raise RuntimeError("two files would get the same name")
    taken = [d for d in dsts if d not in srcs and os.path.lexists(d)]
    if taken:
        raise RuntimeError(f"destination already exists: {os.path.basename(taken[0])}")
    _mkdirs(tmp_dir)
    at = []   # [where the file is now, where it came from]
    try:
        for i, (s, d) in enumerate(moves):
            t = os.path.join(tmp_dir, f"{i:04d}{os.path.splitext(d)[1]}")
            os.rename(s, t)
            at.append([t, s])
        for i, (s, d) in enumerate(moves):
            _mkdirs(os.path.dirname(d))
            if os.path.lexists(d):   # appeared meanwhile (an import into the emptied slot)
                raise RuntimeError(f"destination already exists: {os.path.basename(d)}")
            os.rename(at[i][0], d)
            at[i][0] = d
    except Exception:
        # through the temp folder again, so files that swap names never land on each other
        lost = []
        for i, a in enumerate(at):
            if os.path.dirname(a[0]) != tmp_dir:
                t = os.path.join(tmp_dir, f"{i:04d}_back")
                try:
                    os.rename(a[0], t)
                    a[0] = t
                except OSError:
                    lost.append(a[0])
        for cur, src in at:
            try:
                if cur not in lost and not os.path.lexists(src):
                    os.rename(cur, src)
                elif cur not in lost:
                    lost.append(cur)
            except OSError:
                lost.append(cur)
        if lost:
            config.diag_log("ERROR", f"Move failed and {len(lost)} file(s) could not be put back, first: {lost[0]}")
        raise
    finally:
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


def _wait_sonarr_cmd(cmd_id, timeout_s=180):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        st = http_pool.arr_req("sonarr", "GET", f"/api/v3/command/{int(cmd_id)}", timeout=15)
        if str(st.get("status") or "").lower() in ("completed", "failed", "aborted", "cancelled"):
            return str(st.get("status") or "").lower()
        time.sleep(2)
    return "timeout"


def _rescan_after_moves(sid, moved, monitored_before=None):
    """Sonarr takes each moved file in again on its own, and a notification script can hold it up 10 s per file:
    71 Pokemon files needed over 3 minutes, and everything after it worked with 'missing' episodes that were there.
    Waits as long as the number of files needs, then gives the episodes their monitoring back (Sonarr turns it
    off when a file leaves its slot). -> True when Sonarr is done"""
    limit = 180 + 30 * int(moved)
    c = http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RescanSeries", "seriesId": sid}, timeout=20)
    if _wait_sonarr_cmd(c["id"], limit) != "completed":
        print(f"[WARN] Sonarr had not finished rescanning series {sid} after {limit // 60} minutes")
        return False
    if monitored_before:
        now = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or []
        for state in (True, False):
            ids = [int(e["id"]) for e in now if e.get("hasFile") and monitored_before.get(int(e["id"])) is state and bool(e.get("monitored")) is not state]
            if ids:
                http_pool.arr_req("sonarr", "PUT", "/api/v3/episode/monitor", payload={"episodeIds": ids, "monitored": state}, timeout=30)
    return True


def _all_proven_dups(targets):
    keys = [t.get("audit_key") for t in targets]
    if not all(keys):
        return False
    with db.db_conn() as c:
        rows = c.execute(f"SELECT reason FROM arr_audits WHERE audit_key IN ({','.join('?' * len(keys))})", keys).fetchall()
    return len(rows) == len(keys) and all(any(k in (r["reason"] or "") for k in _PROVEN_BULK) for r in rows)


def _untrack_finished_downloads(sid, series_title):
    """A finished download Sonarr still tracks is imported again into the slots a remap empties: Saint Seiya's
    DragsterPS 'S02' pack refilled S02E01-16 minutes after its files were moved to S01E16-31. Before moving, such
    downloads leave Sonarr's queue; the client keeps them (still seeding), nothing is blocklisted. -> count"""
    try:
        q = http_pool.arr_req("sonarr", "GET", f"/api/v3/queue?pageSize=2000&seriesIds={int(sid)}", timeout=60) or {}
    except Exception as ex:
        print(f"[WARN] Remap: could not read Sonarr's queue for {series_title}: {ex}")
        return 0
    seen, n = set(), 0
    for r in q.get("records") or []:
        if int(r.get("seriesId") or 0) != int(sid) or str(r.get("status") or "").lower() != "completed":
            continue
        dl = r.get("downloadId") or r["id"]
        if dl in seen:
            continue
        seen.add(dl)
        try:
            http_pool.arr_req("sonarr", "DELETE", f"/api/v3/queue/{int(r['id'])}?removeFromClient=false&blocklist=false", timeout=60)
            config.diag_log("REMAP", f"{series_title}: stopped Sonarr tracking finished download '{r.get('title')}' before moving its files "
                                     "(it would import them again into the emptied slots); the client keeps it")
            n += 1
        except Exception as ex:
            print(f"[WARN] Remap: could not untrack {r.get('title')}: {ex}")
    return n


def shoko_forget_moved(old_paths):
    """For files moved on disk: Shoko's records that still point only at the old location (gone now) are removed
    (the record, never a file), and the import folders are rescanned so Shoko hashes the files at their new paths
    and links them again. -> number of records removed"""
    removed, seen = 0, set()
    for p in old_paths:
        name = os.path.basename(p or "")
        if not name:
            continue
        try:
            r = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(name, safe='')}?includeAbsolutePaths=true", timeout=20)
        except Exception:
            continue
        for f in (r.get("List", []) if isinstance(r, dict) else (r or [])):
            fid = int(f.get("ID") or 0)
            locs = f.get("Locations") or []
            if not fid or fid in seen or not locs:
                continue
            if (any(os.path.exists(l.get("AbsolutePath") or "") or l.get("IsAccessible") for l in locs)
                    or not all(l.get("AbsolutePath") for l in locs)):
                continue   # still somewhere on disk (Shoko also sees folders this container doesn't, like Radarr's)
            seen.add(fid)
            try:
                http_pool.shoko_req("DELETE", f"/api/v3/File/{fid}?removeFiles=false&removeFolder=false", timeout=30)
                removed += 1
            except Exception as ex:
                print(f"[WARN] Shoko: could not forget stale record {fid}: {ex}")
    if removed:
        try:
            try:   # newer Shoko calls import folders 'managed folders'
                base, folders = "ManagedFolder", http_pool.shoko_req("GET", "/api/v3/ManagedFolder", timeout=20) or []
            except Exception:
                base, folders = "ImportFolder", http_pool.shoko_req("GET", "/api/v3/ImportFolder", timeout=20) or []
            for fo in folders:
                http_pool.shoko_req("GET", f"/api/v3/{base}/{int(fo['ID'])}/Scan", timeout=30)
        except Exception as ex:
            print(f"[WARN] Shoko rescan after cleanup: {ex}")
    return removed


def execute_sonarr_remap(series_title, batch_ctx=None):
    if not config.audit_lock.acquire(blocking=False):
        return False, "Another audit/remap is already running"
    try:
        def _rprog(step, txt, sub=""):
            if batch_ctx:
                config.set_state(running=True, stage="remap", cur=batch_ctx[0], total=batch_ctx[1], op_started=batch_ctx[2], sub=f"Show {batch_ctx[0]}/{batch_ctx[1]}: {series_title} — {sub or txt}", progress=txt)
            else:
                config.set_state(running=True, stage="remap", cur=step, total=4, sub=sub or txt, progress=txt)
        if not batch_ctx:
            config.set_state(op_started=time.time())
        _rprog(1, f"Building remap plan for {series_title}...", "Step 1/4: Checking Sonarr & disk")
        res = build_remap_plan(series_title)
        if res.get("error"):
            return False, res["error"]
        if not res["mount_ok"]:
            return False, res["mount_msg"]
        plan = res["plan"]
        if not plan:
            return False, f"0 safe remaps for {series_title} ({len(res['skipped'])} skipped)"

        spath, sid = res["path"], res["series_id"]
        # Sonarr forgets where a moved file came from (release name, download, original path): record it first
        origins = {}
        try:
            efs_now = {int(e["id"]): e for e in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=30) or [])}
            imports = origin.import_records(sid)
            for m in plan:
                ef = efs_now.get(int(m["ef_id"]))
                if ef:
                    origins[m["audit_key"]] = origin.capture(sid, ef, imports)
        except Exception as ox:
            print(f"[WARN] Remap: could not record file origins for {series_title}: {ox}")
        monitored = {}
        try:
            monitored = {int(e["id"]): bool(e.get("monitored")) for e in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])}
        except Exception as mx:
            print(f"[WARN] Remap: could not record what is monitored for {series_title}: {mx}")
        _untrack_finished_downloads(sid, series_title)
        tmp_dir = os.path.join(spath, "_remap_tmp")
        _rprog(2, f"Remapping {series_title}: moving {len(plan)} file(s) atomically...", f"Step 2/4: Atomic move ({len(plan)} files)")
        staged, journal, moves = [], [], []
        for m in plan:
            sc_journal = [[sc_src, os.path.splitext(m["dst_path"])[0] + suffix] for sc_src, suffix in _remap_find_sidecars(m["src_path"])]
            staged.append((None, m["dst_path"], sc_journal, m["audit_key"]))
            journal.append({"src": m["src_path"], "dst": m["dst_path"], "sidecars": sc_journal, "audit_key": m["audit_key"],
                            "cur": m["cur"], "dst_slot": m["dst"], "origin": origins.get(m["audit_key"])})
            moves.append((m["src_path"], m["dst_path"]))
            moves += [(a, b) for a, b in sc_journal]
        # the journal is stored before anything moves: a crash half-way leaves a record of what belongs where
        with db.db_conn() as c:
            hist_id = c.execute("INSERT INTO remap_history (series_id, title, path, file_count, moves_json, status) VALUES (?, ?, ?, ?, ?, 'moving')",
                                (sid, series_title, spath, len(journal), json.dumps(journal, ensure_ascii=False))).lastrowid
        try:
            _move_all(moves, tmp_dir)
        except Exception:
            with db.db_conn() as c:
                c.execute("UPDATE remap_history SET status='failed' WHERE id=?", (hist_id,))
            raise
        with db.db_conn() as c:
            c.execute("UPDATE remap_history SET status='applied' WHERE id=?", (hist_id,))

        _rprog(3, f"Remapped {len(staged)} files in {series_title} — running Sonarr RescanSeries...", "Step 3/4: Sonarr RescanSeries")
        rescanned = _rescan_after_moves(sid, len(staged), monitored)
        _rprog(4, f"Running Sonarr RenameSeries for {series_title}...", "Step 4/4: Sonarr RenameSeries")
        c2 = http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RenameSeries", "seriesIds": [sid]}, timeout=20)
        _wait_sonarr_cmd(c2["id"], 180 + 5 * len(staged))
        try:
            kept = origin.rebind_by_slot(sid, [(j["origin"], _slot_of(j["dst_slot"])) for j in journal if j.get("origin")])
            print(f"[REMAP] Kept the origin of {kept} moved file(s) for {series_title}")
        except Exception as ox:
            print(f"[WARN] Remap: could not re-attach file origins for {series_title}: {ox}")

        try:
            http_pool.shoko_req("GET", "/api/v3/Action/RemoveMissingFiles/true", timeout=30)
        except Exception as sx:
            print(f"[WARN] Post-remap Shoko RemoveMissingFiles failed: {sx}")
        # Shoko's own cleanup can fail (HTTP 500), and then it can't take the moved files in at their new paths
        # ('UNIQUE constraint failed: VideoLocal.Hash': the old record still owns the hash). Forget each moved
        # file's old record directly, then let Shoko rescan.
        try:
            n = shoko_forget_moved([j["src"] for j in journal])
            if n:
                print(f"[REMAP] Shoko: forgot {n} stale record(s) of moved files; rescanning")
        except Exception as fx:
            print(f"[WARN] Post-remap Shoko cleanup: {fx}")

        with db.db_conn() as c:
            c.executemany("UPDATE arr_audits SET status='remapped', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", [(x[3],) for x in staged])
        retry_slots = []
        vac_list = res.get("vacated") or []
        if vac_list and rescanned:      # an unfinished rescan shows episodes as missing that are there
            try:
                eps_after = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=20) or []
                after_by_id = {int(e["id"]): e for e in eps_after if e.get("id")}
                retry_ids = []
                for v in vac_list:
                    ep_now = after_by_id.get(int(v["ep_id"]))
                    if ep_now and not ep_now.get("hasFile") and ep_now.get("monitored"):
                        retry_ids.append(int(v["ep_id"]))
                        retry_slots.append(v["slot"])
                if retry_ids:
                    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": retry_ids}, timeout=20)
            except Exception as rx:
                print(f"[WARN] Post-remap vacated EpisodeSearch failed ({series_title}): {rx}")
        retry_str = f" + retrying search for {len(retry_slots)} vacated slot(s) ({', '.join(retry_slots[:5])})" if retry_slots else ""
        msg = f"Remapped {len(staged)} file(s) for {series_title}, synced Sonarr & cleaned Shoko paths{retry_str}!"
        config.set_state(progress=msg)
        print(f"[REMAP] {msg}")
        config.diag_log("REMAP", msg)
        return True, msg if rescanned else msg + " Sonarr is still rescanning."
    except Exception as e:
        config.diag_log("ERROR", f"Remap failed ({series_title}): {e}")
        config.set_state(progress=f"Remap error ({series_title}): {e}")
        return False, f"Remap error: {e}"
    finally:
        if not batch_ctx and not config.scan_lock.locked():
            config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0)
        config.audit_lock.release()


def undo_sonarr_remap(history_id):
    """Atomically reverse a previously applied remap from remap_history & resync Sonarr + Shoko."""
    if not config.audit_lock.acquire(blocking=False):
        return False, "Another audit/remap is already running"
    try:
        with db.db_conn() as c:
            row = c.execute("SELECT * FROM remap_history WHERE id=? AND status='applied'", (int(history_id),)).fetchone()
        if not row:
            return False, f"Remap history #{history_id} not found or already reverted"
        title, sid, spath = row["title"], int(row["series_id"]), row["path"]
        moves = json.loads(row["moves_json"] or "[]")
        if not moves:
            return False, "Empty remap journal"

        # Verify files still exist at their post-remap destinations (note: Sonarr RenameSeries may have renamed them; match by SxxEyy in dst dir!)
        resolved, sidecars = [], []
        for m in moves:
            dst, orig_src = m["dst"], m["src"]
            cur_actual = dst if os.path.exists(dst) else None
            if not cur_actual:
                # Sonarr RenameSeries likely added full episode title after SxxEyy — locate by exact SxxEyy tag!
                ms = parser._RE_SE.search(os.path.basename(dst))
                d_dir = os.path.dirname(dst)
                if ms and os.path.isdir(d_dir):
                    tag = f"s{int(ms.group(1)):02d}e{int(ms.group(2)):02d}"
                    cands = [os.path.join(d_dir, fn) for fn in os.listdir(d_dir) if tag in fn.lower() and os.path.splitext(fn)[1].lower() == os.path.splitext(dst)[1].lower()]
                    if len(cands) == 1:
                        cur_actual = cands[0]
            if not cur_actual:
                return False, f"Cannot safely undo: file moved/deleted since remap ({os.path.basename(dst)})"
            resolved.append((cur_actual, orig_src, m.get("audit_key")))
            stem = os.path.splitext(cur_actual)[0]
            for sc_src, sc_dst in m.get("sidecars") or []:   # subtitles go back with their video, also after Sonarr renamed it
                suffix = sc_dst[len(os.path.splitext(dst)[0]):]
                now_at = next((p for p in (sc_dst, stem + suffix) if os.path.exists(p)), None)
                if now_at:
                    sidecars.append((now_at, sc_src))

        config.set_state(running=True, stage="remap", cur=1, total=3, op_started=time.time(), sub=f"Reverting {len(resolved)} files in {title}", progress=f"Undoing remap for {title} ({len(resolved)} files)...")
        # an episode downloaded again since the remap may hold an old name now: then nothing moves, instead of replacing it
        _move_all([(cur_p, orig_p) for cur_p, orig_p, _ in resolved] + sidecars, os.path.join(spath, "_remap_undo_tmp"))
        staged = resolved

        config.set_state(stage="remap", cur=2, total=3, sub="Sonarr RescanSeries...", progress=f"Reverted {len(staged)} files in {title} — rescanning Sonarr...")
        _rescan_after_moves(sid, len(staged))
        try:
            back = [(m["origin"], m.get("cur") and _slot_of(m["cur"]) or _slot_of(m["src"])) for m in moves if m.get("origin")]
            origin.rebind_by_slot(sid, [(o, sl) for o, sl in back if sl], via="remap-undo")
        except Exception as ox:
            print(f"[WARN] Undo remap: could not re-attach file origins for {title}: {ox}")
        config.set_state(stage="remap", cur=3, total=3, sub="Cleaning Shoko paths...", progress=f"Syncing Shoko paths for {title}...")
        try:
            http_pool.shoko_req("GET", "/api/v3/Action/RemoveMissingFiles/true", timeout=30)
        except Exception:
            pass

        with db.db_conn() as c:
            c.execute("UPDATE remap_history SET status='reverted' WHERE id=?", (int(history_id),))
            aks = [(ak,) for _, _, ak in staged if ak]
            if aks:
                c.executemany("UPDATE arr_audits SET status='open', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", aks)
        msg = f"Undid remap for {title} ({len(staged)} files restored & Sonarr rescanned)!"
        config.diag_log("UNDO_REMAP", msg)
        config.set_state(progress=msg)
        return True, msg
    except Exception as e:
        config.diag_log("ERROR", f"Undo remap #{history_id} failed: {e}")
        return False, f"Undo remap failed: {e}"
    finally:
        if not config.scan_lock.locked():
            config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0)
        config.audit_lock.release()


# Actions that move files / wait on Sonarr commands: run them through the job queue
HEAVY_AI_ACTIONS = {"remap_show", "cross_series_move"}

_file_audit_lock = threading.Lock()
_file_audit_ids = set()


def queue_file_audit(file_id):
    """Batch SignalR FileMatched events: many events -> one queued job sharing one ArrIndex."""
    with _file_audit_lock:
        _file_audit_ids.add(int(file_id))
    return jobs.submit("audit_files", "Audit newly matched Shoko files", _run_queued_file_audits)


def _run_queued_file_audits():
    with _file_audit_lock:
        ids = sorted(_file_audit_ids)
        _file_audit_ids.clear()
    if not ids:
        return True, "No newly matched files to audit"
    mappings.MAPPINGS.refresh_if_needed()
    arr_idx = clients.ArrIndex(load_history=True)
    cache = clients.ScanCache()
    ignored = _ignored_audit_titles()
    flagged, failed = 0, 0
    for fid in ids:
        try:
            full_f = http_pool.shoko_req("GET", f"/api/v3/File/{fid}?include=XRefs&include=AbsolutePaths", timeout=10)
            if not full_f or not full_f.get("ID"):
                continue
            hits = _audit_single_shoko_file_vs_arr(full_f, arr_idx, mappings.MAPPINGS, cache, ignored)
            flagged += sum(1 for h in hits if upsert_arr_audit(**h))
        except Exception as e:
            failed += 1
            print(f"[WARN] Batched file audit #{fid} failed: {e}")
    msg = f"Audited {len(ids)} newly matched file(s): {flagged} *Arr mismatch(es)" + (f", {failed} failed" if failed else "")
    if flagged:
        config.diag_log("SIGNALR_AUDIT", msg)
    return failed < len(ids), msg


def execute_all_sonarr_remaps():
    config.set_state(running=True, stage="remap", cur=0, total=0, sub="Scanning all safe shows...", op_started=time.time(), progress="Building Remap All plan...")
    prev = build_all_remap_preview()
    if not prev["mount_ok"]:
        config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0, progress="Remap All aborted: " + prev["mount_msg"])
        return False, "Remap All aborted: " + prev["mount_msg"]
    shows, done_shows, done_files, t_start = prev["shows"], 0, 0, time.time()
    for b_idx, s in enumerate(shows, 1):
        ok, _ = execute_sonarr_remap(s["title"], batch_ctx=(b_idx, len(shows), t_start))
        if ok:
            done_shows += 1
            done_files += s["safe"]
    done_msg = f"Remap All complete: fixed {done_files} file(s) across {done_shows}/{len(shows)} show(s)!"
    config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0, progress=done_msg)
    return True, done_msg


# ==============================================================================
# LLM SAFE TASK PLANNER (WITH SEADEX + ANIBRIDGE + SEARXNG)
# ==============================================================================

_RE_SLOT_LBL = re.compile(r"^(S\d{1,2}E\d{1,4})", re.I)


def _deletes_meant_to_research(days=30):
    """Deleted audit rows whose fix was 'delete + re-search'. Rows from before v8.6 have no fix_action,
    so the intent is read from the executed AI task that deleted them (its payload lists the audit keys)."""
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM arr_audits WHERE status IN ('deleted','blocklisted') AND COALESCE(fix_action,'') IN ('search','') "
            "AND updated_at >= datetime('now', ?)", (f"-{int(days)} days",)).fetchall()]
        legacy_keys = set()
        for t in c.execute("SELECT payload_json FROM ai_tasks WHERE status='executed' AND action='delete_blocklist_search'"):
            try:
                legacy_keys.update(tg.get("audit_key") for tg in (json.loads(t["payload_json"] or "{}").get("targets") or []))
            except Exception:
                pass
    return [r for r in rows if r.get("fix_action") == "search" or r["audit_key"] in legacy_keys]


def restore_missed_researches():
    """Sonarr/Radarr 'Unmonitor deleted episodes/movies' turns monitoring off when a wrong file is deleted,
    so the replacement is never downloaded. For deletes that were meant to re-download, turn monitoring
    back on and search, once per slot. Slots deleted with 'Delete & Unmonitor' are never touched."""
    rows = _deletes_meant_to_research()
    if not rows:
        return True, "No deleted slots waiting for a re-download"
    clients.invalidate_arr_lists()
    sers = {s.get("title"): s for s in clients.sonarr_series_list()} if config.ANIME_SONARR_URL else {}
    movies = {m.get("title"): m for m in clients.radarr_movie_list()} if config.ANIME_RADARR_URL else {}
    eps_cache, fixed, done_keys = {}, [], []
    for r in rows:
        try:
            if r["arr_type"] == "sonarr":
                s, m = sers.get(r["title"]), _RE_SLOT_LBL.match((r.get("target_label") or "").strip())
                if not s or not m:
                    continue
                sid = int(s["id"])
                if sid not in eps_cache:
                    eps_cache[sid] = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=20) or []
                slot = m.group(1).upper()
                ep = next((e for e in eps_cache[sid] if f"S{int(e.get('seasonNumber') or 0):02d}E{int(e.get('episodeNumber') or 0):02d}" == slot), None)
                if not ep:
                    continue
                if not ep.get("hasFile") and not ep.get("monitored"):
                    arrs.monitor([int(ep["id"])], True)
                    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": [int(ep["id"])]}, timeout=15)
                    fixed.append(f"{r['title']} {slot}")
            else:
                mv = movies.get(r["title"])
                if not mv:
                    continue
                if not mv.get("hasFile") and not mv.get("monitored"):
                    http_pool.arr_req("radarr", "PUT", "/api/v3/movie/editor", payload={"movieIds": [int(mv["id"])], "monitored": True}, timeout=15)
                    http_pool.arr_req("radarr", "POST", "/api/v3/command", payload={"name": "MoviesSearch", "movieIds": [int(mv["id"])]}, timeout=15)
                    fixed.append(r["title"])
            done_keys.append((r["audit_key"],))   # checked once: a later manual unmonitor is respected
        except Exception as ex:
            print(f"[WARN] Re-arming re-download for {r['title']} failed: {ex}")
    if done_keys:
        with db.db_conn() as c:
            c.executemany("UPDATE arr_audits SET fix_action='search_restored' WHERE audit_key=?", done_keys)
    if fixed:
        msg = f"Re-monitored & searched {len(fixed)} deleted slot(s) that the *Arr had unmonitored: " + ", ".join(fixed[:8])
        print(f"[REARM] {msg}")
        config.diag_log("REARM", msg)
        return True, msg
    return True, f"Checked {len(done_keys)} deleted slot(s): all already monitored or re-downloaded"


def _previously_deleted_slots(arr_type, title, targets):
    """[(slot, deleted_at)] for target slots that an earlier delete already emptied (different *Arr file)."""
    out = []
    try:
        with db.db_conn() as c:
            rows = c.execute("SELECT target_label, audit_key, updated_at FROM arr_audits WHERE status IN ('deleted','blocklisted') AND arr_type=? AND title=?", (arr_type, title)).fetchall()
    except Exception:
        return out
    for t in targets:
        lbl = (t.get("target_label") or "").strip()
        m = _RE_SLOT_LBL.match(lbl)
        for r in rows:
            if r["audit_key"] == t.get("audit_key"):
                continue
            rl = (r["target_label"] or "").strip()
            same = (m and rl.upper().startswith(m.group(1).upper())) or (arr_type == "radarr" and rl.split(" — ")[0] == lbl.split(" — ")[0])
            if same:
                out.append((m.group(1).upper() if m else "movie", r["updated_at"] or ""))
                break
    return out


def build_cross_series_plan(source_title, items):
    mappings.MAPPINGS.refresh_if_needed()
    sers = clients.sonarr_series_list()
    src_ser = next((s for s in sers if s.get("title") == source_title), None)
    if not src_ser:
        return None
    src_sid, src_tvdb, src_path = int(src_ser["id"]), int(src_ser.get("tvdbId") or 0), src_ser.get("path") or ""
    ser_by_tvdb = {int(s["tvdbId"]): s for s in sers if s.get("tvdbId")}
    src_efiles = {int(ef["id"]): ef for ef in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={src_sid}", timeout=15) or [])}
    src_eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={src_sid}", timeout=15) or []
    src_ep_by_ef = {int(e["episodeFileId"]): e for e in src_eps if e.get("episodeFileId")}
    dst_eps_cache, seen_dst = {}, set()
    moves, already_have, dst_titles = [], [], set()

    for it in items:
        if it["stage"] != "post_hash" or not it.get("arr_file_id"):
            continue
        ef_id = int(it["arr_file_id"])
        ef = src_efiles.get(ef_id)
        if not ef:
            continue
        m_aid = re.search(r"AniDB #(\d+)", it.get("actual_label") or "")
        ms = _RE_SHOKO_ED2K_LBL.search(it.get("actual_label") or "")
        if not m_aid or not ms:
            continue
        aid, ep_t, ep_n = int(m_aid.group(1)), ms.group(1), int(ms.group(2))
        ab_all = mappings.MAPPINGS.resolve_anidb_to_tvdb(aid, ep_t, ep_n)
        other = [(tid, s_n, es) for tid, s_n, es in ab_all if int(tid) != src_tvdb and int(tid) in ser_by_tvdb and es]
        if not other:
            continue
        tid, ds, des = other[0]
        de = int(des[0])
        dst_ser = ser_by_tvdb[int(tid)]
        dst_sid, dst_title, dst_root = int(dst_ser["id"]), dst_ser["title"], dst_ser.get("path") or ""
        if dst_sid not in dst_eps_cache:
            dst_eps_cache[dst_sid] = {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)): e for e in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={dst_sid}", timeout=15) or [])}
        dst_ep = dst_eps_cache[dst_sid].get((int(ds), de))
        if not dst_ep:
            continue
        dst_titles.add(dst_title)
        src_ep = src_ep_by_ef.get(ef_id)
        src_slot = f"S{int(src_ep.get('seasonNumber') or 0):02d}E{int(src_ep.get('episodeNumber') or 0):02d}" if src_ep else it["target_label"][:6]
        if dst_ep.get("hasFile"):
            already_have.append({"audit_key": it["audit_key"], "arr_file_id": ef_id, "src_slot": src_slot, "dst_title": dst_title, "dst_slot": f"S{int(ds):02d}E{de:02d}"})
        else:
            dkey = (dst_sid, int(ds), de)
            if dkey in seen_dst:
                continue
            seen_dst.add(dkey)
            src_f = ef.get("path") or os.path.join(src_path, ef.get("relativePath") or "")
            cands = [os.path.join(dst_root, "Specials"), os.path.join(dst_root, "Season 00")] if int(ds) == 0 else [os.path.join(dst_root, f"Season {int(ds):02d}"), os.path.join(dst_root, f"Season {int(ds)}")]
            dst_dir = next((d for d in cands if os.path.isdir(d)), dst_root)
            dst_name = _remap_build_name(os.path.basename(src_f), dst_title, int(ds), de)
            moves.append({
                "audit_key": it["audit_key"], "arr_file_id": ef_id, "src_sid": src_sid, "dst_sid": dst_sid,
                "src_slot": src_slot, "src_ep_id": int(src_ep["id"]) if src_ep and src_ep.get("id") else None,
                "src_monitored": bool(src_ep.get("monitored")) if src_ep else False,
                "dst_title": dst_title, "dst_slot": f"S{int(ds):02d}E{de:02d}",
                "src_path": src_f, "dst_path": os.path.join(dst_dir, dst_name),
            })
    if not moves and not already_have:
        return None
    mount_ok = all(os.path.exists(m["src_path"]) and os.path.isdir(os.path.dirname(m["dst_path"]) or "/") for m in moves) if moves else True
    return {"src_sid": src_sid, "moves": moves, "already_have": already_have, "dst_titles": sorted(dst_titles), "mount_ok": mount_ok}


def execute_cross_series_move(source_title, payload):
    if not config.audit_lock.acquire(blocking=False):
        raise RuntimeError("Another audit/remap job is already running")
    try:
        moves = payload.get("moves") or []
        if not moves or len(moves) > 10:
            raise RuntimeError("Invalid cross-series move count (1-10 allowed)")
        src_sid = int(moves[0]["src_sid"])
        dst_sids = sorted({int(m["dst_sid"]) for m in moves})
        moved_keys, retry_eps = [], []
        for m in moves:   # all checked before the first file moves
            if not os.path.exists(m["src_path"]):
                raise RuntimeError(f"Source missing on disk: {m['src_path']}")
            if os.path.exists(m["dst_path"]):
                raise RuntimeError(f"Destination already exists: {m['dst_path']}")
        for m in moves:
            _mkdirs(os.path.dirname(m["dst_path"]))
            sidecars = _remap_find_sidecars(m["src_path"])
            os.rename(m["src_path"], m["dst_path"])
            for sc_src, suf in sidecars:
                os.rename(sc_src, os.path.splitext(m["dst_path"])[0] + suf)
            moved_keys.append((m["audit_key"],))
            if m.get("src_ep_id") and m.get("src_monitored"):
                retry_eps.append((int(m["src_ep_id"]), m["src_slot"]))
        for sid_x in [src_sid] + dst_sids:
            c1 = http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RescanSeries", "seriesId": sid_x}, timeout=20)
            _wait_sonarr_cmd(c1["id"])
            c2 = http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RenameSeries", "seriesIds": [sid_x]}, timeout=20)
            _wait_sonarr_cmd(c2["id"])
        try:
            http_pool.shoko_req("GET", "/api/v3/Action/RemoveMissingFiles/true", timeout=30)
        except Exception:
            pass
        retry_slots = []
        if retry_eps:
            try:
                eps_after = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={src_sid}", timeout=20) or []
                by_id = {int(e["id"]): e for e in eps_after if e.get("id")}
                rids = [eid for eid, sl in retry_eps if by_id.get(eid) and not by_id[eid].get("hasFile") and by_id[eid].get("monitored")]
                retry_slots = [sl for eid, sl in retry_eps if eid in rids]
                if rids:
                    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "EpisodeSearch", "episodeIds": rids}, timeout=20)
            except Exception:
                pass
        with db.db_conn() as c:
            c.executemany("UPDATE arr_audits SET status='remapped', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", moved_keys)
        dst_lbl = ", ".join(sorted({m["dst_title"] for m in moves}))
        r_str = f" + retrying {source_title} ({', '.join(retry_slots[:5])})" if retry_slots else ""
        msg = f"Moved {len(moves)} file(s) from {source_title} -> {dst_lbl}, synced both Sonarr shows{r_str}!"
        config.diag_log("REMAP", msg)
        return msg
    finally:
        config.audit_lock.release()


def run_ai_task_planner(only_title=None):
    if not config.audit_lock.acquire(blocking=False):
        return False, "Another audit/remap/planner job is already running"
    used_llm = False
    try:
        mappings.MAPPINGS.refresh_if_needed()
        with db.db_conn() as c:
            if only_title:
                rows = [dict(r) for r in c.execute("SELECT * FROM arr_audits WHERE status='open' AND title=?", (only_title,)).fetchall()]
            else:
                rows = [dict(r) for r in c.execute("SELECT * FROM arr_audits WHERE status='open' ORDER BY title").fetchall()]
        # A file alert whose file is already gone (deleted by Auto-Guard, Sonarr or a person) has nothing left to decide
        gone = []
        for r in rows:
            if r.get("stage") in ("post_hash", "dup_cross_app", "dup_same") and r.get("arr_file_id"):
                try:
                    http_pool.arr_req(r["arr_type"], "GET", f"/api/v3/{'episodefile' if r['arr_type'] == 'sonarr' else 'moviefile'}/{int(r['arr_file_id'])}", timeout=15)
                except Exception as ex:
                    if "404" in str(ex) or "does not exist" in str(ex):
                        gone.append(r["audit_key"])
        if gone:
            with db.db_conn() as c:
                c.executemany("UPDATE arr_audits SET status='resolved', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", [(k,) for k in gone])
            print(f"[ARR-AUDIT] Closed {len(gone)} alert(s) whose file is already gone")
            rows = [r for r in rows if r["audit_key"] not in set(gone)]
        if not rows:
            return True, "No open Arr Guard items to plan."

        groups = {}
        for r in rows:
            groups.setdefault((r["arr_type"], r["title"]), []).append(r)
        glist = sorted(groups.items(), key=lambda x: -len(x[1]))
        total_g = len(glist)
        cache = clients.ScanCache()
        config.set_state(running=True, stage="ai_plan", cur=0, total=total_g, sub="Preparing AI task plans...", op_started=time.time(), progress=f"AI Task Planner: analyzing {total_g} show(s)...")

        planned = 0
        for idx, ((atype, title), items) in enumerate(glist, 1):
            config.set_state(stage="ai_plan", cur=idx, total=total_g, sub=f"{title} ({len(items)} alert(s))", progress=f"AI Task Planner ({idx}/{total_g}): {title}")
            pre_items = [x for x in items if x["stage"] == "pre_rename"]
            stuck_items = [x for x in items if x["stage"] == "stuck_queue"]
            post_items = [x for x in items if x["stage"] == "post_hash"]
            dup_cross_items = [x for x in items if x["stage"] == "dup_cross_app"]

            if dup_cross_items and len(dup_cross_items) == len(items):
                del_targets = [x for x in dup_cross_items if x.get("arr_file_id")]
                payload = {"audit_keys": [x["audit_key"] for x in items]}
                if 1 <= len(del_targets) <= 3:
                    action, conf = "delete_unmonitor", 95
                    lbl = dup_cross_items[0]["target_label"]
                    qual_note, sonarr_better = "", False
                    if len(del_targets) == 1 and del_targets[0].get("shoko_file_id"):
                        try:
                            m_r = re.search(r"Also in Radarr:\s*(.+?)\s*\|\|", del_targets[0].get("actual_label") or "")
                            if m_r:
                                sr = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(m_r.group(1).strip(), safe='')}", timeout=10)
                                rlst = sr.get("List", []) if isinstance(sr, dict) else (sr or [])
                                if rlst:
                                    _, _, qual_note, sonarr_better = llm_agent.compare_duplicate_quality(int(del_targets[0]["shoko_file_id"]), int(rlst[0]["ID"]), cache=cache)
                        except Exception:
                            pass
                    if sonarr_better:
                        action, conf = "manual_review", 75
                        summary = f"Sonarr S00 copy appears HIGHER quality than Radarr ({qual_note}) — verify before deleting Sonarr S00!"
                    else:
                        q_sfx = f" [{qual_note}]" if qual_note else ""
                        summary = (
                            f"Cross-app movie duplicate in both Sonarr ({lbl}) and Radarr; delete & unmonitor Sonarr S00 copy to keep Radarr movie.{q_sfx}"
                            if len(del_targets) == 1 else
                            f"{len(del_targets)} cross-app movie duplicates in Sonarr S00 and Radarr; delete & unmonitor Sonarr copies to keep Radarr movies."
                        )
                        payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in del_targets]
                else:
                    action, conf, summary = "manual_review", 50, f"Cross-app duplicate ({len(del_targets)} files) requires manual review."
                tkey = f"{atype}|{title}"
                with db.db_conn() as c:
                    c.execute(
                        "INSERT INTO ai_tasks (task_key, arr_type, title, action, confidence, summary, payload_json, status, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', CURRENT_TIMESTAMP) "
                        "ON CONFLICT(task_key) DO UPDATE SET action=excluded.action, confidence=excluded.confidence, "
                        "summary=excluded.summary, payload_json=excluded.payload_json, status='proposed', updated_at=CURRENT_TIMESTAMP",
                        (tkey, atype, title, action, conf, summary, json.dumps(payload, ensure_ascii=False))
                    )
                planned += 1
                continue

            # Every open file is, by Shoko's hash, an episode of another show, and the Hunter itself grabbed each one
            # under a cleaned name: the Hunter's own mistake, never your file. 'Mazinger Edition Z: The Impact!' (2009)
            # imported as Mazinger Z (1972) S01E01-26 sat as manual_review because the model would not plan a delete.
            foreign = [x for x in post_items if x.get("arr_file_id") and x.get("severity") == "blatant"
                       and "NOT Sonarr show TMDB" in (x.get("reason") or "")]
            rest = [x for x in items if x not in foreign]
            if (atype == "sonarr" and foreign and rest and len(foreign) <= MAX_PROVEN_DUP_DELETES
                    and all(x["stage"] == "post_hash" and "Actually belongs in Sonarr S" in (x.get("reason") or "") for x in rest)
                    and all(_hunter_grabbed(x) for x in foreign)):
                # files of this show that only sit in the wrong slot (the Mazinger Z Infinity film filed as S01E10,
                # really S00E04) are moved first; the wrong-show files are removed on the next pass. The model saw
                # the mix and asked for manual review, so nothing happened to either.
                summary = (f"Move {len(rest)} misplaced file(s) to the slot Shoko's hash names first; then remove "
                           f"{len(foreign)} file(s) proven to be another show.")
                with db.db_conn() as c:
                    c.execute(
                        "INSERT INTO ai_tasks (task_key, arr_type, title, action, confidence, summary, payload_json, status, updated_at) "
                        "VALUES (?, ?, ?, 'remap_show', 95, ?, ?, 'proposed', CURRENT_TIMESTAMP) "
                        "ON CONFLICT(task_key) DO UPDATE SET action=excluded.action, confidence=excluded.confidence, "
                        "summary=excluded.summary, payload_json=excluded.payload_json, status='proposed', updated_at=CURRENT_TIMESTAMP",
                        (f"{atype}|{title}", atype, title, summary, json.dumps({"audit_keys": [x["audit_key"] for x in items]}, ensure_ascii=False)))
                planned += 1
                continue
            if (atype == "sonarr" and foreign and len(foreign) == len(items) and len(foreign) <= MAX_PROVEN_DUP_DELETES
                    and all(_hunter_grabbed(x) for x in foreign)):
                other = (re.search(r"Shoko ED2K matched '([^']+)'", foreign[0].get("reason") or "") or [None, "another show"])[1]
                payload = {"audit_keys": [x["audit_key"] for x in items],
                           "targets": [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in foreign]}
                summary = (f"Shoko's hash proves {len(foreign)} file(s) the Hunter grabbed are '{other}', not {title}: "
                           f"delete, blocklist and search again.")
                with db.db_conn() as c:
                    c.execute(
                        "INSERT INTO ai_tasks (task_key, arr_type, title, action, confidence, summary, payload_json, status, updated_at) "
                        "VALUES (?, ?, ?, 'delete_blocklist_search', 95, ?, ?, 'proposed', CURRENT_TIMESTAMP) "
                        "ON CONFLICT(task_key) DO UPDATE SET action=excluded.action, confidence=excluded.confidence, "
                        "summary=excluded.summary, payload_json=excluded.payload_json, status='proposed', updated_at=CURRENT_TIMESTAMP",
                        (f"{atype}|{title}", atype, title, summary, json.dumps(payload, ensure_ascii=False)))
                planned += 1
                continue

            remap_info = {"safe": 0, "skipped": 0, "mount_ok": False, "pattern": "none", "sample_moves": [], "sample_skips": []}
            if atype == "sonarr" and post_items:
                try:
                    rp = build_remap_plan(title)
                    rplan = rp.get("plan") or []
                    cross_main, deltas = 0, set()
                    for m in rplan:
                        cs, ce = int(m["cur"][1:3]), int(m["cur"][4:])
                        ds, de = int(m["dst"][1:3]), int(m["dst"][4:])
                        if cs > 0 and ds > 0:
                            if cs != ds:
                                cross_main += 1
                            else:
                                deltas.add(de - ce)
                    if not rplan:
                        pat = "none"
                    elif cross_main >= 3 and (cross_main * 4 >= len(rplan) or len(deltas) >= 4):
                        pat = "cross_season_scramble"
                    elif len(deltas) <= 2:
                        pat = "uniform_shift"
                    else:
                        pat = "mixed_swap"
                    remap_info = {
                        "safe": len(rplan), "skipped": len(rp.get("skipped") or []),
                        "mount_ok": bool(rp.get("mount_ok")), "pattern": pat,
                        "sample_moves": [f"{m['cur']}->{m['dst']}" for m in rplan[:5]],
                        "sample_skips": [f"{s['label']}: {s['reason']}" for s in (rp.get("skipped") or [])[:4]],
                    }
                except Exception:
                    pass

            # SeaDex trust signal lookup via AniDB -> AniList ID from actual_label
            seadex_groups = []
            m_aid = re.search(r"AniDB #(\d+)", items[0].get("actual_label") or "")
            if m_aid:
                al_id = mappings.MAPPINGS.anidb_to_anilist(int(m_aid.group(1)))
                if al_id:
                    seadex_groups = clients.seadex_lookup(al_id, cache=cache)

            sample_rsns = " ".join(x.get("reason") or "" for x in items[:5])
            rows_ev = []
            for x in [i for i in items if i["stage"] in ("post_hash", "dup_same")][:6]:
                try:
                    ev = evidence.gather(x, cache)
                    ev["repeat"] = bool(x.get("arr_file_id")) and bool(_previously_deleted_slots(atype, title, [x]))
                    w_sig, w_warn = evidence.signals(ev, x)
                    rows_ev.append((x, ev, w_sig, w_warn))
                except Exception as eex:
                    print(f"[WARN] Evidence for {title} failed: {eex}")
            ev_by_key = {x["audit_key"]: (ev, w_sig, w_warn) for x, ev, w_sig, w_warn in rows_ev}
            for x, ev, w_sig, w_warn in rows_ev:
                x["_evidence"] = evidence.as_lines(ev, w_sig, w_warn, x)[1:]
            ev_lines = [evidence.as_lines(ev, w_sig, w_warn, x) for x, ev, w_sig, w_warn in rows_ev]
            fast_res = None
            if post_items and len(post_items) == len(items) and all("Possible S00 Alternate Cut / Special:" in (x.get("reason") or "") for x in post_items):
                fast_res = ("dismiss_alt_order", 90, "S00 alternate cut/special intentionally shares an AniDB episode with the main episode — dismiss to keep both.", {"audit_keys": [x["audit_key"] for x in items]})
            elif atype == "sonarr" and post_items and len(post_items) == len(items) and remap_info["safe"] == 0:
                is_comp = True
                for x in post_items:
                    r_txt = x.get("reason") or ""
                    m_se = re.match(r"S(\d+)E(\d+)", x.get("target_label") or "")
                    ms_e = _RE_SHOKO_ED2K_LBL.search(x.get("actual_label") or "")
                    if not (m_se and ms_e and int(m_se.group(1)) > 0 and int(ms_e.group(2)) > 2 * int(m_se.group(2)) and (" + " in r_txt or r_txt.count(" / ") >= 2)):
                        is_comp = False
                        break
                if is_comp:
                    fast_res = ("dismiss_alt_order", 90, "Multi-short TVDB compilation (multiple short AniDB episodes bundled per TVDB episode) — dismiss as alt-ordering.", {"audit_keys": [x["audit_key"] for x in items]})
            if not fast_res and atype == "sonarr" and post_items and len(post_items) == len(items) and remap_info["safe"] == 0 and "Wrong Duplicate Episode!" not in sample_rsns:
                try:
                    csp = build_cross_series_plan(title, post_items)
                    if csp:
                        dst_n = ", ".join(csp["dst_titles"])
                        if csp["moves"] and not csp["already_have"] and csp["mount_ok"] and len(csp["moves"]) <= 10:
                            mv_lbl = ", ".join(f"{m['src_slot']}->{m['dst_slot']}" for m in csp["moves"][:4])
                            fast_res = ("cross_series_move", 95, f"Wrong Sonarr show! {len(csp['moves'])} file(s) belong to '{dst_n}' ({mv_lbl}), which is missing them — move losslessly & retry vacated slots in '{title}'.", {"audit_keys": [x["audit_key"] for x in items], "moves": csp["moves"]})
                        elif csp["already_have"] and not csp["moves"] and len(csp["already_have"]) <= 3:
                            ah_lbl = ", ".join(f"{a['src_slot']}={a['dst_slot']}" for a in csp["already_have"][:4])
                            fast_res = ("delete_blocklist_search", 95, f"Cross-series duplicate! Files belong to '{dst_n}' ({ah_lbl}), which ALREADY has them — delete, blocklist & re-search '{title}'.", {"audit_keys": [x["audit_key"] for x in items], "targets": [{"audit_key": a["audit_key"], "arr_file_id": a["arr_file_id"]} for a in csp["already_have"]]})
                except Exception as cex:
                    print(f"[WARN] Cross-series check failed ({title}): {cex}")
            if not fast_res and rows_ev:
                rule = evidence.decide(rows_ev)
                if rule:
                    r_act, r_conf, r_sum, r_extra = rule
                    r_pl = {"audit_keys": [x["audit_key"] for x in items]}
                    r_pl.update(r_extra)
                    if r_act == "remap_show":
                        if remap_info.get("safe", 0) > 0:
                            r_pl["safe_count"] = remap_info["safe"]
                        else:
                            r_act, r_conf = "manual_review", 70
                            r_sum = r_sum.replace("move it (remap)", "move it with Preview Remap (no safe automatic move found)")
                    if r_act in ("delete_blocklist_search", "delete_unmonitor"):
                        r_pl["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in post_items if x.get("arr_file_id")]
                    fast_res = (r_act, r_conf, r_sum, r_pl)
            if fast_res:
                action, conf, summary, payload = fast_res
                payload["evidence"] = ev_lines
                tkey = f"{atype}|{title}"
                with db.db_conn() as c:
                    c.execute(
                        "INSERT INTO ai_tasks (task_key, arr_type, title, action, confidence, summary, payload_json, status, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', CURRENT_TIMESTAMP) "
                        "ON CONFLICT(task_key) DO UPDATE SET action=excluded.action, confidence=excluded.confidence, "
                        "summary=excluded.summary, payload_json=excluded.payload_json, status='proposed', updated_at=CURRENT_TIMESTAMP",
                        (tkey, atype, title, action, conf, summary, json.dumps(payload, ensure_ascii=False))
                    )
                planned += 1
                continue

            web_hits = []
            if post_items and "Exact ED2K duplicate" not in sample_rsns and "Wrong Duplicate Episode!" not in sample_rsns:
                web_hits = clients.searxng_search(f'"{title}" TVDB AniDB episode order DVD broadcast', mappings.MAPPINGS, cache=cache)[:3]

            order_info = None
            if atype == "sonarr":
                try:
                    oi = clients.sonarr_order_info(title=title)
                    order_info = oi if oi and len(oi.get("available") or []) > 1 else None
                except Exception:
                    order_info = None
            tmdb_orders = []
            if atype == "sonarr" and config.TMDB_API_KEY:
                try:
                    ser = next((x for x in clients.sonarr_series_list() if x.get("title") == title), None)
                    tmdb_orders = animedb.tmdb_episode_orders((ser or {}).get("tmdbId"))
                except Exception:
                    tmdb_orders = []
            samples = [{"stage": x["stage"], "severity": x["severity"], "arr_thinks": x["target_label"], "shoko_truth": x["actual_label"][:220], "reason": (x["reason"] or "")[:280], "measured_evidence": x.get("_evidence") or []} for x in items[:5]]
            clients.wait_for_vram_budget()
            used_llm = True
            prompt = (
                "You are a careful anime library advisor recommending ONE safe action for human approval.\n"
                "Choose ONLY from:\n"
                "- 'remap_show': Lossless atomic in-place remap in Sonarr (ONLY if remap_info.safe > 0 and remap_info.pattern != 'cross_season_scramble'; if pattern is 'cross_season_scramble' like broadcast-vs-chronological, choose 'dismiss_alt_order').\n"
                "- 'delete_blocklist_search': Delete wrong/duplicate file(s), blocklist via /history/failed, and re-search (ONLY for <= 3 confirmed wrong/duplicate files; ALWAYS use this for regular-season S01+ 'Wrong Duplicate Episode!' where another slot already holds that episode).\n"
                "- 'delete_unmonitor': Delete Sonarr S00 duplicate & unmonitor when stage is 'dup_cross_app' (valid copy already in Radarr).\n"
                "- 'blocklist_queue': Cancel & blocklist bad pre-rename download in queue.\n"
                "- 'rescue_queue': Smart-import a stuck 'Manual Interaction Required' queue item.\n"
                "- 'dismiss_alt_order': Leave files untouched & dismiss ONLY for intentional TVDB vs AniDB ordering differences (Broadcast vs Chronological, DVD vs Aired, or S00 alternate-cut specials like Open Matte / Deculture Edition). NEVER choose this for 'radarr' movies, 'Exact ED2K duplicate', 'dup_cross_app', or regular-season (S01+) 'Wrong Duplicate Episode!'. If remap_info.safe > 0 for shifted/swapped episodes (not intentional broadcast-vs-chronological like Haruhi), prefer 'remap_show'.\n"
                "- 'switch_order': Switch the show in Sonarr to another TVDB episode order listed under TVDB ORDERS (e.g. 'dvd' or 'absolute') "
                "when the files consistently follow that order (AniDB/DVD numbering, scrambled broadcast order, one long season vs split seasons) "
                "and its episode count fits; set \"order\" to that type. Sonarr renumbers every episode, so only when most alerts share that one cause.\n"
                "- 'manual_review': Ambiguous, dup_same needing human choice, >3 deletions needed, or unsafe to automate.\n\n"
                f"SHOW: {title} ({atype}) | OPEN ALERTS: {len(items)}\n"
                f"TVDB ORDERS: {json.dumps(order_info, ensure_ascii=False) if order_info else 'unknown'}\n"
                f"TMDB EPISODE ORDERS (other sites' alternative orders, for reference): {json.dumps(tmdb_orders, ensure_ascii=False) if tmdb_orders else 'none known'}\n"
                f"DRY-RUN REMAP INFO: {json.dumps(remap_info, ensure_ascii=False)}\n"
                f"SEADEX BEST GROUPS: {json.dumps(seadex_groups, ensure_ascii=False)}\n"
                f"SAMPLE ALERTS: {json.dumps(samples, ensure_ascii=False)}\n"
                f"WEB ORDERING CLUES: {json.dumps(web_hits, ensure_ascii=False)}\n"
                'Respond ONLY with JSON: {"action":"remap_show"|"delete_blocklist_search"|"delete_unmonitor"|"blocklist_queue"|"rescue_queue"|"dismiss_alt_order"|"switch_order"|"manual_review","order":"(switch_order only)","confidence":0-100,"summary":"1 concise sentence"}'
            )

            action, conf, summary, inv_extra = "manual_review", 40, "Needs manual review", {}
            dup_same_items = [x for x in items if x["stage"] == "dup_same"]
            need_investigate = (atype == "radarr") or bool(dup_same_items) or (bool(post_items) and remap_info["safe"] == 0 and "Wrong Duplicate Episode!" not in sample_rsns)
            try:
                if need_investigate:
                    j = llm_agent.investigate_arr_show(atype, title, items, remap_info, seadex_groups, cache=cache) or {}
                else:
                    resp = http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/chat", payload={
                        "model": config.OLLAMA_MODEL, "stream": False, "think": False, "keep_alive": "2m",
                        "options": {"temperature": 0.1, "num_ctx": config.LLM_NUM_CTX, "num_predict": 300},
                        "messages": [{"role": "user", "content": prompt}],
                    }, timeout=120)
                    txt = ((resp.get("message") or {}).get("content") or "").strip()
                    idx_j = txt.find("{")
                    j = json.JSONDecoder().raw_decode(txt, idx_j)[0] if idx_j >= 0 else {}
                cand = str(j.get("action") or "manual_review")
                if cand in ("remap_show", "delete_blocklist_search", "delete_unmonitor", "delete_extra_dup", "blocklist_queue", "rescue_queue", "dismiss_alt_order", "propose_override", "manual_review"):
                    action = cand
                elif cand == "switch_order" and order_info:
                    want = str(j.get("order") or "").lower()
                    if want and want != str(order_info.get("current")).lower() and want in {str(x.get("type")).lower() for x in order_info["available"]}:
                        action = cand
                        inv_extra = {**j, "_order": want}
                conf = max(0, min(100, int(j.get("confidence") or 0)))
                summary = str(j.get("summary") or "")[:340]
                inv_extra = j
            except Exception as ex:
                summary = f"Planner error: {ex}"[:220]

            # Hard safety guardrails
            payload = {"audit_keys": [x["audit_key"] for x in items]}
            if action == "switch_order":
                payload.update({"order": (inv_extra or {}).get("_order") or (inv_extra or {}).get("order"), "series_id": (order_info or {}).get("series_id"),
                                "from": (order_info or {}).get("current")})
            main_wrong_dups = [
                x for x in post_items
                if ("Wrong Duplicate Episode!" in (x.get("reason") or "") or "Exact ED2K duplicate" in (x.get("reason") or ""))
                and (not (x.get("target_label") or "").startswith("S00") or "Exact ED2K duplicate" in (x.get("reason") or ""))
            ]
            # 'Alternate order' is about how files are numbered, never about a download in the queue, and never when the
            # plan itself says the files are another show (the planner wrote 'spin-off/sequel, not the original' and
            # still chose to dismiss: Fist of the Blue Sky)
            pre_items = [x for x in items if x.get("stage") == "pre_rename"]
            if action == "dismiss_alt_order" and (pre_items or re.search(r"(?i)spin-?off|sequel|prequel|remake|reboot|different (show|series)|not the (original|same)|wrong (show|series)", summary or "")):
                bl = [x for x in pre_items if x.get("queue_id")]
                if pre_items and len(bl) == len(items):
                    action, conf = "blocklist_queue", min(conf, 85)
                    summary = f"[Guardrail: queued grabs can't be an alternate order; they are the wrong release] Cancel & blocklist {len(bl)} queued grab(s). {summary}"
                else:
                    action, conf = "manual_review", min(conf, 55)
                    summary = f"[Guardrail: the plan says these are another show, which isn't an alternate order] {summary}"
            if action == "dismiss_alt_order" and (atype == "radarr" or dup_cross_items or main_wrong_dups):
                if atype == "radarr":
                    action, conf = "manual_review", min(conf, 50)
                    summary = "[Guardrail: Radarr movies cannot be dismissed as TVDB/AniDB alt-ordering] Verify wrong movie match & Delete/Blocklist."
                elif main_wrong_dups and len(main_wrong_dups) == len(post_items) and not dup_cross_items:
                    del_targets = [x for x in main_wrong_dups if x.get("arr_file_id")]
                    if 1 <= len(del_targets) <= 3:
                        action, conf = "delete_blocklist_search", 90
                        summary = f"[Guardrail: confirmed duplicate/wrong episode, not alt ordering] Delete, blocklist & re-search {del_targets[0]['target_label']}."
                        payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in del_targets]
                    else:
                        action, conf = "manual_review", 50
                else:
                    action, conf = "manual_review", min(conf, 50)
                    summary = f"[Guardrail: cannot alt-order dismiss cross-app/duplicate alert] {summary}"
            elif action == "delete_unmonitor":
                del_targets = [x for x in dup_cross_items if x.get("arr_file_id")]
                if not del_targets or len(del_targets) > 3:
                    action, conf = "manual_review", min(conf, 50)
                    summary = f"[Guardrail: delete_unmonitor requires 1-3 dup_cross_app files] {summary}"
                else:
                    payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in del_targets]
            elif action == "remap_show":
                if remap_info["safe"] <= 0:
                    action, conf = "manual_review", min(conf, 50)
                    summary = f"[Guardrail: 0 safe remaps] {summary}"
                elif remap_info.get("pattern") == "cross_season_scramble":
                    action, conf = "dismiss_alt_order", 85
                    summary = f"[Guardrail: cross-season scramble (likely broadcast vs chronological alt-ordering)] {summary}"
                else:
                    payload["safe_count"] = remap_info["safe"]
            elif action == "delete_blocklist_search":
                del_targets = [x for x in post_items if x.get("arr_file_id")]
                non_blatant = [x for x in del_targets if x.get("severity") != "blatant" and "Wrong Duplicate Episode!" not in (x.get("reason") or "") and "Exact ED2K duplicate" not in (x.get("reason") or "")]
                s00_non_dup = [x for x in del_targets if (x.get("target_label") or "").startswith("S00") and "Wrong Duplicate Episode!" not in (x.get("reason") or "") and "Exact ED2K duplicate" not in (x.get("reason") or "")]
                proven_all = bool(del_targets) and all(any(k in (x.get("reason") or "") for k in _PROVEN_BULK) for x in del_targets)
                if not del_targets or len(del_targets) > (MAX_PROVEN_DUP_DELETES if proven_all else 3):
                    action, conf = "manual_review", min(conf, 50)
                    summary = f"[Guardrail: bulk delete >3 files blocked ({len(del_targets)} files)] {summary}"
                elif non_blatant or s00_non_dup:
                    action, conf = "manual_review", min(conf, 55)
                    summary = f"[Guardrail: warn/non-duplicate S00 mismatch cannot auto-plan delete; verify before deleting] {summary}"
                else:
                    payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in del_targets]
                    repeat = _previously_deleted_slots(atype, title, del_targets)
                    if repeat:
                        # Undead Unluck S00E01: deleted + re-searched, Sonarr grabbed the same mislabeled episode again
                        when = ", ".join(f"{s} on {d[:10]}" for s, d in repeat)
                        if atype == "sonarr":
                            action, conf = "delete_unmonitor", min(conf, 85)
                            payload["blocklist"] = True
                            summary = (f"[Repeat: {when} was already deleted and re-searched, and the new download is the same wrong episode] "
                                       f"Searching again would likely grab it a third time: delete, blocklist and UNMONITOR this slot instead. "
                                       f"Grab a correct release by hand later if one exists.")
                        else:
                            action, conf = "manual_review", min(conf, 55)
                            summary = f"[Repeat: {when} was already deleted and re-searched, and Radarr downloaded the wrong movie again] Pick a release by hand. {summary}"
            elif action == "blocklist_queue" and not pre_items:
                action, conf = "manual_review", min(conf, 50)
            elif action == "delete_extra_dup":
                cand_fid = inv_extra.get("delete_arr_file_id")
                dup_cands = [x for x in dup_same_items if x.get("arr_file_id")]
                chosen = next((x for x in dup_cands if cand_fid and int(x["arr_file_id"]) == int(cand_fid)), None)
                if chosen is None and not cand_fid and len(dup_cands) == 1:
                    chosen = dup_cands[0]
                if not chosen:
                    # e.g. xxxHOLiC: the model argued for deleting the copy the audit keeps
                    action, conf = "manual_review", min(conf, 55)
                    summary = f"[Guardrail: AI picked a file that is not the audit's extra copy; compare both copies yourself] {summary}"
                else:
                    # every copy the audit itself marked as the extra one goes in the same plan (SEED Destiny S00E05 and
                    # S00E06: Special Editions III and IV, both also in Mobile Suit Gundam SEED S00E09/E10)
                    extra = [chosen] + [x for x in dup_cands if x is not chosen and "likely holds the wrong file" in (x.get("reason") or "")
                                        and "likely holds the wrong file" in (chosen.get("reason") or "")]
                    extra = extra[:3]
                    payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in extra]
                    # Deterministic text: the model's own wording has contradicted the file actually deleted
                    summary = (f"Delete the extra cop{'y' if len(extra) == 1 else 'ies'} in " + "; ".join(x.get('target_label') or 'this slot' for x in extra)
                               + " and unmonitor " + ("that slot" if len(extra) == 1 else "those slots")
                               + f" (the episode already has a file in another slot, so a monitored empty slot would only download it again). Audit: {chosen.get('reason') or ''}")
            elif action == "propose_override":
                radarr_yr_conflict = False
                if atype == "radarr" and post_items:
                    m_ry = re.search(r"\((\d{4})\)", post_items[0].get("target_label") or "")
                    m_sy = re.search(r"\((\d{4})\)", post_items[0].get("actual_label") or "")
                    if m_ry and m_sy and abs(int(m_ry.group(1)) - int(m_sy.group(1))) >= 1:
                        radarr_yr_conflict = True
                if radarr_yr_conflict and len(post_items) <= 3 and all(x.get("arr_file_id") for x in post_items):
                    action, conf = "delete_blocklist_search", 95
                    summary = f"[Guardrail: Shoko ED2K cryptographic match year ({m_sy.group(1)}) != Radarr movie year ({m_ry.group(1)}) — confirmed different movie!] Delete, blocklist & re-search."
                    payload["targets"] = [{"audit_key": x["audit_key"], "arr_file_id": int(x["arr_file_id"])} for x in post_items]
                else:
                    ov = inv_extra.get("override_rule") if isinstance(inv_extra.get("override_rule"), dict) else {}
                    rt = str(ov.get("rule_type") or "ignore_audit")
                    if rt not in ("ignore_audit", "map_series"):
                        rt = "ignore_audit"
                    payload["override_rule"] = {"rule_type": rt, "title": str(ov.get("title") or title), "tvdb_id": ov.get("tvdb_id"), "season": ov.get("season"), "anidb_id": ov.get("anidb_id"), "ep_offset": int(ov.get("ep_offset") or 0), "note": str(ov.get("note") or summary)[:200]}
            elif action == "rescue_queue":
                if not stuck_items:
                    action, conf = "manual_review", min(conf, 50)
                else:
                    payload["audit_keys"] = [x["audit_key"] for x in stuck_items]

            # Evidence gate: a delete needs two independent wrong-file signals, whatever the AI said
            if action in ("delete_blocklist_search", "delete_unmonitor") and payload.get("targets"):
                weak = [t for t in payload["targets"] if t["audit_key"] in ev_by_key and not evidence.delete_allowed(ev_by_key[t["audit_key"]][1])]
                if weak:
                    n_sig = len(ev_by_key[weak[0]["audit_key"]][1])
                    action, conf = "manual_review", min(conf, 55)
                    payload.pop("targets", None)
                    summary = f"[Evidence: only {n_sig} wrong-file signal(s), deleting needs 2: check the evidence below] {summary}"
            elif action == "delete_extra_dup" and payload.get("targets"):
                e = ev_by_key.get(payload["targets"][0]["audit_key"])
                sus = [w for w in (e[2] if e else []) if w.startswith("link_suspect")]
                if sus:
                    action, conf = "manual_review", min(conf, 50)
                    payload.pop("targets", None)
                    summary = f"[Evidence] Don't delete: {sus[0].split(': ', 1)[1]}. This is probably a different video that Shoko linked to the same episode; fix the link in Shoko instead."
            payload["evidence"] = ev_lines

            tkey = f"{atype}|{title}"
            with db.db_conn() as c:
                c.execute("""
                INSERT INTO ai_tasks (task_key, arr_type, title, action, confidence, summary, payload_json, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', CURRENT_TIMESTAMP)
                ON CONFLICT(task_key) DO UPDATE SET
                  action=excluded.action, confidence=excluded.confidence, summary=excluded.summary,
                  payload_json=excluded.payload_json, status='proposed', updated_at=CURRENT_TIMESTAMP
                """, (tkey, atype, title, action, conf, summary, json.dumps(payload, ensure_ascii=False)))
            planned += 1

        if not only_title:
            with db.db_conn() as c:
                c.execute("DELETE FROM ai_tasks WHERE status='proposed' AND task_key NOT IN (SELECT DISTINCT arr_type || '|' || title FROM arr_audits WHERE status='open')")
        if used_llm:
            clients.unload_ollama()
        msg = f"AI Task Planner finished: proposed safe tasks for {planned} show(s)."
        config.diag_log("AI_PLAN", msg)
        config.set_state(progress=msg)
        return True, msg
    except Exception as e:
        config.diag_log("ERROR", f"AI Task Planner failed: {e}")
        config.set_state(progress=f"AI Planner error: {e}")
        if used_llm:
            clients.unload_ollama()
        return False, str(e)
    finally:
        if not config.scan_lock.locked():
            config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0)
        config.audit_lock.release()


def _drop_stale_duplicate_targets(atype, targets):
    """A 'Wrong Duplicate Episode!' file is deleted only while the copy it duplicates is still there, checked right
    before the delete: Sword Art Online's 'Alicization 18.5: Recollection' lost both copies in one minute (the
    release pass removed the S00E24 copy as the worse one, then this task removed the new S00E23 copy as a duplicate of
    the S00E24 copy planned an hour earlier). -> (targets to delete, targets kept)"""
    keep, stale = [], []
    if atype != "sonarr":
        return targets, []
    for tg in targets:
        try:
            with db.db_conn() as c:
                r = c.execute("SELECT reason FROM arr_audits WHERE audit_key=?", (tg.get("audit_key"),)).fetchone()
            m = re.search(r"Valid copy already exists at S(\d{1,2})E(\d{1,4})", (r["reason"] if r else "") or "")
            k = re.search(r"kept copy: Shoko file #(\d+)", (r["reason"] if r else "") or "")
            if k and not m:
                # 'Two different slots hold ...': the copy that stays must still be on disk, by Shoko's own look
                kf = http_pool.shoko_req("GET", f"/api/v3/File/{int(k.group(1))}?include=AbsolutePaths", timeout=20) or {}
                alive = any(l.get("IsAccessible", True) for l in kf.get("Locations") or [])
                (keep if alive else stale).append(tg)
                if not alive:
                    print(f"[ARR-GUARD] kept file {tg['arr_file_id']}: the other copy (Shoko file #{k.group(1)}) is gone")
                continue
            if not m:
                keep.append(tg)
                continue
            ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(tg['arr_file_id'])}", timeout=15) or {}
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ef.get('seriesId') or 0)}", timeout=30) or [] if ef.get("seriesId") else []
            if any(int(e.get("seasonNumber") or 0) == int(m.group(1)) and int(e.get("episodeNumber") or 0) == int(m.group(2))
                   and e.get("hasFile") and int(e.get("episodeFileId") or 0) != int(tg["arr_file_id"]) for e in eps):
                keep.append(tg)
            else:
                stale.append(tg)
                with db.db_conn() as c:
                    c.execute("UPDATE arr_audits SET status='resolved', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (tg.get("audit_key"),))
                print(f"[ARR-GUARD] kept file {tg['arr_file_id']}: its valid copy S{int(m.group(1)):02d}E{int(m.group(2)):02d} is gone")
        except Exception:
            stale.append(tg)   # unknown: keep the file
    return keep, stale


def _absolute_special_slot(ef_id):
    """Terra Formars S00E02 is also TVDB's number 2. -> [episode id] when this file's one slot is such a monitored special"""
    try:
        sid = (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ef_id)}", timeout=15) or {}).get("seriesId")
        eps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(sid)}", timeout=30) or [] if e.get("episodeFileId") == int(ef_id)]
    except Exception:
        return []
    return [int(e["id"]) for e in eps] if len(eps) == 1 and int(eps[0].get("seasonNumber") or 0) == 0 and eps[0].get("absoluteEpisodeNumber") and eps[0].get("monitored") else []


def execute_approved_ai_task(task_key):
    with db.db_conn() as c:
        t = c.execute("SELECT * FROM ai_tasks WHERE task_key=?", (task_key,)).fetchone()
    if not t:
        raise RuntimeError("AI task not found")
    act, atype, title = t["action"], t["arr_type"], t["title"]
    payload = json.loads(t["payload_json"] or "{}")
    clients.invalidate_arr_lists()   # plans must see Sonarr/Radarr exactly as they are now

    if act == "remap_show":
        # Runs inside the job queue; only mark executed when the remap really succeeded
        ok, rmsg = execute_sonarr_remap(title)
        if not ok:
            raise RuntimeError(rmsg)
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return rmsg
    if act == "switch_order":
        # never automatic (Auto-Guard only runs remaps, dismissals and proven duplicate deletes): an approved switch
        sid, order = int(payload.get("series_id") or 0), str(payload.get("order") or "")
        info = clients.sonarr_order_info(series_id=sid) if sid else None
        if not info or order not in {str(x.get("type")) for x in info["available"]}:
            raise RuntimeError("That episode order isn't available for this show anymore")
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v5/series/{sid}", timeout=30)
        ser["seasonType"] = order
        http_pool.arr_req("sonarr", "PUT", f"/api/v5/series/{sid}", payload=ser, timeout=60)
        http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RefreshSeries", "seriesIds": [sid]}, timeout=30)
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
            c.execute("UPDATE arr_audits SET status='resolved', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND title=? AND arr_type=?", (title, atype))
        config.diag_log("ARR_GUARD", f"{title}: Sonarr switched from {payload.get('from')} to {order} order; refreshing (re-audit afterwards)")
        return f"Switched {title} to the {order} episode order in Sonarr; it refreshes and re-reads the files. Re-run the audit to verify."
    if act == "dismiss_alt_order":
        with db.db_conn() as c:
            cur = c.execute("UPDATE arr_audits SET status='alt_order', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND title=? AND arr_type=?", (title, atype))
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
            cnt = cur.rowcount
        return f"Approved: cleared {cnt} alternate-ordering alert(s) for {title}."
    if act == "delete_blocklist_search":
        targets = payload.get("targets") or []
        if not targets or len(targets) > MAX_PROVEN_DUP_DELETES or (len(targets) > 3 and not _all_proven_dups(targets)):
            raise RuntimeError("Task exceeds safe delete limit (max 3 files, or AniDB-hash-proven extra copies)")
        if atype == "sonarr":
            try:
                ef0 = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(targets[0]['arr_file_id'])}", timeout=15) or {}
                if ef0.get("seriesId"):
                    _untrack_finished_downloads(int(ef0["seriesId"]), title)   # or it imports the same copies again
            except Exception:
                pass
        targets, stale = _drop_stale_duplicate_targets(atype, targets)
        msgs = []
        for tg in targets:
            by_hunter = _absolute_special_slot(tg["arr_file_id"]) if atype == "sonarr" else []
            # a special with an absolute number: Sonarr's search only finds the regular episode of that number again
            msgs.append(delete_arr_bad_file(atype, tg["arr_file_id"], audit_key=tg["audit_key"], trigger_search=not by_hunter, blocklist=not by_hunter))
            if by_hunter:
                arrs.monitor(by_hunter, True)
        if stale:
            msgs.append(f"kept {len(stale)} file(s): the 'valid copy' they duplicate is gone now")
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return " | ".join(msgs)
    if act == "sort_duplicates":
        # 1) a better misplaced copy: the worse occupant goes, then the remap moves the better one into its slot
        # 2) a worse misplaced copy: deleted. Monitoring of every slot touched is kept as it was.
        def _keep_monitoring(ef_id, fn):
            ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ef_id)}", timeout=15) or {}
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(ef.get('seriesId') or 0)}", timeout=20) or [] if ef.get("seriesId") else []
            mon = [int(e["id"]) for e in eps if e.get("episodeFileId") == int(ef_id) and e.get("monitored")]
            out = fn()
            if mon:
                arrs.monitor(mon, True)
            return out
        msgs = []
        for up in payload.get("upgrades") or []:
            msgs.append(_keep_monitoring(up["occupant_ef_id"], lambda up=up: delete_arr_bad_file("sonarr", up["occupant_ef_id"], trigger_search=False, blocklist=False)))
        for dr in payload.get("drops") or []:
            msgs.append(_keep_monitoring(dr["arr_file_id"], lambda dr=dr: delete_arr_bad_file("sonarr", dr["arr_file_id"], audit_key=dr["audit_key"], trigger_search=False, blocklist=False)))
        if payload.get("upgrades"):
            ok, rmsg = execute_sonarr_remap(title)
            msgs.append(rmsg if ok else f"remap failed: {rmsg}")
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return " | ".join(str(m) for m in msgs)
    if act == "delete_unmonitor":
        targets = payload.get("targets") or []
        if not targets or len(targets) > 3:
            raise RuntimeError("Task exceeds safe delete limit (max 3 files)")
        msgs = [delete_arr_bad_file(atype, tg["arr_file_id"], audit_key=tg["audit_key"], trigger_search=False, blocklist=bool(payload.get("blocklist")), unmonitor=True) for tg in targets]
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return " | ".join(msgs)
    if act == "blocklist_queue":
        done = 0
        for ak in (payload.get("audit_keys") or []):
            with db.db_conn() as c:
                r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (ak,)).fetchone()
            if r:
                blocklist_arr_queue_item(r["arr_type"], queue_id=r["queue_id"], download_id=r["download_id"], release_title=r["actual_label"], audit_key=ak)
                done += 1
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return f"Blocklisted & removed {done} queued grab(s) for {title}."
    if act == "rescue_queue":
        msgs = [rescue_stuck_queue_item(ak) for ak in (payload.get("audit_keys") or [])]
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return " | ".join(msgs)
    if act == "delete_extra_dup":
        targets = payload.get("targets") or []
        if not targets or len(targets) > 3:
            raise RuntimeError("Task exceeds safe delete limit (max 3 files)")
        targets, stale = _drop_stale_duplicate_targets(atype, targets)
        if not targets:
            raise RuntimeError(f"kept {len(stale)} file(s): the copy they duplicate is gone or could not be checked")
        # unmonitored: the episode has its file in another slot, and Sonarr re-downloads a monitored empty slot
        msgs = [delete_arr_bad_file(atype, tg["arr_file_id"], audit_key=tg["audit_key"], trigger_search=False, blocklist=False,
                                    unmonitor=(atype == "sonarr")) for tg in targets]
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return " | ".join(msgs)
    if act == "cross_series_move":
        msg = execute_cross_series_move(title, payload)
        with db.db_conn() as c:
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return msg
    if act == "propose_override":
        ov = payload.get("override_rule") or {}
        rt = ov.get("rule_type") or "ignore_audit"
        ov_t = ov.get("title") or title
        db.add_override(rt, title=ov_t, tvdb_id=ov.get("tvdb_id"), season=ov.get("season"), anidb_id=ov.get("anidb_id"), ep_offset=int(ov.get("ep_offset") or 0), note=ov.get("note") or "")
        with db.db_conn() as c:
            if rt == "ignore_audit":
                c.execute("UPDATE arr_audits SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND LOWER(title)=LOWER(?)", (ov_t,))
            c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (task_key,))
        return f"Saved permanent override ({rt}) for {ov_t}!"
    raise RuntimeError(f"Task action '{act}' requires manual review")


def execute_all_safe_nondestructive_tasks():
    with db.db_conn() as c:
        tasks = [dict(r) for r in c.execute("SELECT * FROM ai_tasks WHERE status='proposed' AND confidence >= 90 AND action IN ('remap_show', 'dismiss_alt_order') AND task_key IN (SELECT DISTINCT arr_type || '|' || title FROM arr_audits WHERE status='open') ORDER BY action, title").fetchall()]
    if not tasks:
        config.set_state(progress="No safe non-destructive AI tasks (>=90%) to approve.")
        return True, "No safe non-destructive AI tasks (>=90%) to approve."
    dismissed, remaps = 0, []
    for t in tasks:
        if t["action"] == "dismiss_alt_order":
            with db.db_conn() as c:
                c.execute("UPDATE arr_audits SET status='alt_order', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND title=? AND arr_type=?", (t["title"], t["arr_type"]))
                c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (t["task_key"],))
            dismissed += 1
        elif t["action"] == "remap_show":
            remaps.append(t)
    t_start, remapped = time.time(), 0
    for idx, t in enumerate(remaps, 1):
        ok, _ = execute_sonarr_remap(t["title"], batch_ctx=(idx, len(remaps), t_start))
        if ok:
            remapped += 1
            with db.db_conn() as c:
                c.execute("UPDATE ai_tasks SET status='executed', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (t["task_key"],))
    done_msg = f"Approved safe AI tasks: {remapped}/{len(remaps)} remapped, {dismissed} alt-order dismissed."
    config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0, progress=done_msg)
    return True, done_msg


_PROVEN_DUP = ("Wrong Duplicate Episode!", "Exact ED2K duplicate")
# more than 3 files at once only when AniDB's hash proves each one: an extra copy, or another show altogether (a whole
# 'Mazinger Edition Z: The Impact!' remux pack imported as Mazinger Z (1972) S01E01-26)
_PROVEN_BULK = _PROVEN_DUP + ("NOT Sonarr show TMDB",)
MAX_PROVEN_DUP_DELETES = 30   # extra copies AniDB's hash proves, whose episode keeps a valid copy: a whole pack imported twice


def _both_copies_proven(row):
    """'Two different slots hold' the same Shoko episode, and AniDB's hash links BOTH files to it: they are the same
    episode, so deleting the extra one loses nothing (its slot is unmonitored). Mobile Suit Gundam SEED S00E09/E10
    and SEED Destiny S00E05/E06 both list Special Editions III and IV."""
    m = re.search(r"kept copy: Shoko file #(\d+)", row.get("reason") or "")
    if not m or "Two different slots hold" not in (row.get("reason") or "") or not row.get("shoko_file_id"):
        return False
    try:
        # the copy that goes must be tied by AniDB's hash; the one kept may also be your own manual link (you said
        # which episode it is: the Lupin III S00E52 remux of 'Lupin the 3rd vs. Cat's Eye')
        return (evidence._link_source(int(row["shoko_file_id"])) == "anidb_hash"
                and evidence._link_source(int(m.group(1))) in ("anidb_hash", "manual"))
    except Exception:
        return False


def _radarr_copy_as_good(row):
    """Cross-app duplicate row: Radarr's copy ranks at least as high as Sonarr's (audio, quality, size)."""
    try:
        m = re.search(r"Also in Radarr:\s*(.+?)\s*\|\|", row.get("actual_label") or "")
        if not m or not row.get("arr_file_id"):
            return False
        ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(row['arr_file_id'])}", timeout=15) or {}
        son = os.path.basename(str(ef.get("relativePath") or ""))
        rad = m.group(1)
        mv = next((x for x in clients.radarr_movie_list() if os.path.basename(str((x.get("movieFile") or {}).get("relativePath") or "")) == rad), None)
        rad_size = int(((mv or {}).get("movieFile") or {}).get("size") or 0)
        return (evidence.audio_rank(rad), evidence.quality_rank(rad), rad_size) >= (evidence.audio_rank(son), evidence.quality_rank(son), int(ef.get("size") or 0))
    except Exception:
        return False


def _close_stale_tasks():
    """A proposed plan whose alerts are all resolved or gone has nothing left to do (Mobile Suit Gundam 00: a Smart
    Import plan stayed 'proposed' after both stuck items had been imported). -> number closed"""
    n = 0
    with db.db_conn() as c:
        for t in c.execute("SELECT task_key, payload_json FROM ai_tasks WHERE status='proposed'").fetchall():
            try:
                keys = json.loads(t["payload_json"] or "{}").get("audit_keys") or []
            except Exception:
                continue
            if keys and not any(c.execute("SELECT 1 FROM arr_audits WHERE audit_key=? AND status='open'", (k,)).fetchone() for k in keys):
                c.execute("UPDATE ai_tasks SET status='stale', updated_at=CURRENT_TIMESTAMP WHERE task_key=?", (t["task_key"],))
                n += 1
    return n


def arr_file_there(arr_type, file_id):
    """Sonarr/Radarr still has this file. A lookup that fails for another reason counts as there. -> bool"""
    try:
        return bool(http_pool.arr_req(arr_type, "GET", f"/api/v3/{'episodefile' if arr_type == 'sonarr' else 'moviefile'}/{int(file_id)}", timeout=20))
    except Exception as ex:
        return "404" not in str(ex)


def before_ai():
    """The guard's checks that need no AI, run before the AI is asked about files nothing else could place: samples, remakes and
    copies of another special are deleted in seconds; the AI thought about each for minutes, with the guard waiting behind it. -> removed"""
    if db.get_setting("guard_auto", "false").lower() != "true":
        return 0
    n = 0
    for step in (remove_other_programs, remove_no_specials, remove_same_picture, remove_remake_files):
        try:
            n += int(step() or 0)
        except Exception as ex:
            print(f"[WARN] Before the AI, {step.__name__}: {str(ex)[:120]}")
    return n


def auto_guard():
    """Scheduled Arr Guard pass, so fixes don't wait for a click: plan open findings, apply the safe non-destructive
    tasks (remaps, alt-order dismissals), and carry out deletes ONLY when every file they remove is proven by Shoko's
    hash to be a copy of an episode that already has a file in another slot ('Wrong Duplicate Episode!', 'Exact ED2K
    duplicate'), at 90%+ confidence and at most 3 files. Anything else stays for you to review. -> (ok, message)"""
    if db.get_setting("guard_auto", "false").lower() != "true":
        return True, "Automatic Arr Guard is off"
    _close_stale_tasks()
    for step in (_close_kept_duplicates, shield_protected, remove_same_named_imports, remove_misnamed_specials, remove_other_programs, remove_no_specials, remove_same_picture, remove_remake_files, remove_proven_copies, close_one_file_seasons):
        try:
            step()
        except Exception as ex:
            print(f"[WARN] Arr Guard, {step.__name__}: {str(ex)[:120]}")
    try:
        from . import dupres as _dr
        _dr.shoko_release_pass()
    except Exception as ex:
        print(f"[WARN] Shoko release pass: {ex}")
    try:
        from . import hunter as _h
        _h.undo_numbered_specials()
    except Exception as ex:
        print(f"[WARN] Numbered specials: {ex}")
    with db.db_conn() as c:
        if not c.execute("SELECT 1 FROM arr_audits WHERE status='open' LIMIT 1").fetchone():
            try:
                from . import dupres
                d_done, d_left = dupres.auto_resolve()
            except Exception as ex:
                print(f"[WARN] Auto guard duplicate resolver: {ex}")
                d_done, d_left = 0, 0
            return True, "Arr Guard: nothing open" + (f"; duplicates: {d_done} resolved, {d_left} left for review" if d_done or d_left else "")
    try:
        run_ai_task_planner()
    except Exception as ex:
        print(f"[WARN] Auto guard planner: {ex}")
    _, safe_msg = execute_all_safe_nondestructive_tasks()
    try:
        from . import dupres
        d_done, d_left = dupres.auto_resolve()
        if d_done or d_left:
            safe_msg += f" Duplicates: {d_done} resolved" + (f", {d_left} left for review" if d_left else "") + "."
    except Exception as ex:
        print(f"[WARN] Auto guard duplicate resolver: {ex}")
    done, skipped = [], 0
    with db.db_conn() as c:
        tasks = [dict(r) for r in c.execute("SELECT * FROM ai_tasks WHERE status='proposed' AND confidence >= 90 AND action IN "
                                            "('delete_blocklist_search','delete_unmonitor','delete_extra_dup','sort_duplicates')")]
    for t in tasks:
        if t["action"] == "sort_duplicates":
            # both copies are that episode by AniDB's hash; at most 3 files, and only the worse copy of each goes
            pl = json.loads(t["payload_json"] or "{}")
            ids = [x.get("occupant_ef_id") for x in pl.get("upgrades") or []] + [x.get("arr_file_id") for x in pl.get("drops") or []]
            if 1 <= len(ids) <= 3 and not any(users_own_file("sonarr", i) for i in ids if i):
                try:
                    execute_approved_ai_task(t["task_key"])
                    done.append(t["title"])
                except Exception as ex:
                    print(f"[WARN] Auto guard: {t['title']}: {ex}")
            else:
                skipped += 1
            continue
        targets = (json.loads(t["payload_json"] or "{}").get("targets") or [])
        keys = [x.get("audit_key") for x in targets if x.get("audit_key")]
        if not targets or len(targets) > MAX_PROVEN_DUP_DELETES or len(keys) != len(targets):
            skipped += 1
            continue
        with db.db_conn() as c:
            rows = [dict(r) for r in c.execute(f"SELECT reason, status, actual_label, arr_file_id, shoko_file_id FROM arr_audits WHERE audit_key IN ({','.join('?' * len(keys))})", keys)]
        if len(targets) > 3 and not all(any(k in (r["reason"] or "") for k in _PROVEN_BULK) for r in rows):
            skipped += 1   # more than 3 files: only when AniDB's hash proves every one is an extra copy
            continue
        if t["action"] == "delete_unmonitor" and rows and all(r["status"] == "open" and "Cross-App Duplicate" in (r["reason"] or "") and _radarr_copy_as_good(r) for r in rows):
            # the same AniDB episode by hash in Sonarr and in Radarr: films belong in Radarr, so the Sonarr copy goes
            # when Radarr's is at least as good (Gundam Hathaway: the very same release in both)
            pass
        elif (t["action"] == "delete_blocklist_search" and len(rows) == len(keys)
              and all(r["status"] == "open" and "NOT Sonarr show TMDB" in (r["reason"] or "") and _hunter_grabbed(r) for r in rows)):
            pass   # every file is another show by hash, and the Hunter grabbed each one: its own mistake to undo
        elif len(rows) != len(keys) or not all(r["status"] == "open" and (any(k in (r["reason"] or "") for k in _PROVEN_DUP) or _both_copies_proven(r)) for r in rows):
            skipped += 1
            continue
        if t["action"] != "sort_duplicates" and any(users_own_file(t.get("arr_type") or "sonarr", x["arr_file_id"]) for x in targets if x.get("arr_file_id")):
            skipped += 1   # one of your own files (adopted from your folder): only you delete it
            continue
        try:
            execute_approved_ai_task(t["task_key"])
            done.append(t["title"])
        except Exception as ex:
            print(f"[WARN] Auto guard: {t['title']}: {ex}")
    msg = f"Arr Guard (automatic): {safe_msg} Removed proven duplicate copies for {len(done)} show(s)" + (f" ({', '.join(done[:5])})" if done else "") \
        + (f"; {skipped} task(s) left for review" if skipped else "")
    config.diag_log("ARR_GUARD", msg)
    return True, msg


def _score_arr_vs_shoko_ep(arr_hint, shoko_aid, shoko_ep, shoko_tmdb_movies, mapping_idx):
    """Score how well an *Arr slot matches the Shoko episode (>=50 = matches intended episode, <20 = wrong episode)."""
    if not arr_hint or arr_hint.get("arr") == "path_tags":
        return 0
    if arr_hint.get("media_type") == "movie":
        tm = arr_hint.get("tmdb_id")
        if tm and shoko_tmdb_movies and int(tm) in shoko_tmdb_movies:
            return 100
        if mapping_idx.anidb_matches_external(shoko_aid, tmdb_id=tm, imdb_id=arr_hint.get("imdb_id")) is True:
            return 90
        return -60

    arr_eps = arr_hint.get("episodes") or []
    if not arr_eps or not shoko_ep:
        return 0
    aep = arr_eps[0]
    s_arr, e_arr = int(aep.get("season") or 0), int(aep.get("episode") or 0)
    sc = 0
    # 1. Exact AniBridge coordinate match
    ab_slots = []
    for _, ab_s, ab_es in mapping_idx.resolve_anidb_to_tvdb(shoko_aid, shoko_ep.get("type"), shoko_ep.get("number"), tvdb_id=arr_hint.get("tvdb_id")):
        for ae in ab_es:
            ab_slots.append((ab_s, ae))
    if (s_arr, e_arr) in ab_slots:
        sc += 100

    # 2. Title match vs explicit title conflict
    arr_t, shoko_t = aep.get("title") or "", shoko_ep.get("title") or ""
    if parser.norm_title(arr_t) and parser.norm_title(arr_t) == parser.norm_title(shoko_t):
        sc += 80
    elif parser.titles_genuinely_match(arr_t, shoko_t):
        sc += 55
    elif arr_t and shoko_t and parser.norm_title(arr_t) not in ("tba", "tbd") and not parser._RE_GENERIC_EP.match(parser.norm_title(shoko_t)) and not re.match(r"^(volume|vol|part|complete\s+movie|web)\s*\d*$", parser.norm_title(shoko_t)):
        sc -= 60

    # 3. Air date proximity
    arr_dt, shoko_dt = parser.parse_date(aep.get("air_date")), parser.parse_date(shoko_ep.get("air_date"))
    if arr_dt and shoko_dt:
        gap = abs((arr_dt - shoko_dt).days)
        if gap <= 2:
            sc += 75
        elif gap > 30 and sc < 50:
            sc -= 60

    # 4. Episode number alignment
    if shoko_ep.get("number") in (e_arr, aep.get("absolute"), aep.get("scene_episode"), aep.get("scene_absolute")):
        sc += 20
    return sc


def _audit_duplicate_episode_groups(ep_groups, arr_idx, mapping_idx, cache, ignored_titles):
    """Evaluate all Shoko episodes with 2+ files/locations (Duplicate Episodes + Duplicate Hashes)."""
    hits = []
    for (shoko_sid, shoko_eid), entries in ep_groups.items():
        if len(entries) < 2:
            continue
        shoko_aid = entries[0]["anidb_id"]
        shoko_tmdb_movies = entries[0]["tmdb_movies"]
        shoko_ep, shoko_series_name = None, f"AniDB #{shoko_aid}"
        try:
            eps = clients.shoko_list_episodes(int(shoko_sid), cache=cache)
            shoko_ep = next((e for e in eps if e["episode_id"] == int(shoko_eid)), None)
            shoko_series_name = cache.get_or_set(("shoko_series_name", int(shoko_sid)), lambda: (http_pool.shoko_req("GET", f"/api/v3/Series/{int(shoko_sid)}", timeout=10).get("Name") or f"Series #{shoko_sid}"))
        except Exception:
            pass

        scored = []
        for ent in entries:
            rp = ent["rel_path"]
            fn = os.path.basename(rp.replace("\\", "/"))
            ah = arr_idx.lookup(rp, fn, parser.extract_path_ids(rp))
            if not ah or ah.get("arr") == "path_tags" or not ah.get("arr_file_id"):
                continue
            if (ah.get("title") or "").lower() in ignored_titles:
                continue
            sc = _score_arr_vs_shoko_ep(ah, shoko_aid, shoko_ep, shoko_tmdb_movies, mapping_idx)
            atype = "radarr" if ah.get("media_type") == "movie" else "sonarr"
            if atype == "radarr":
                tlbl = f"{ah.get('title')} ({ah.get('year') or '?'}) — {fn}"
            else:
                aep = (ah.get("episodes") or [{}])[0]
                tlbl = f"S{int(aep.get('season') or 0):02d}E{int(aep.get('episode') or 0):02d} - {aep.get('title') or 'TBA'} [{aep.get('air_date') or '?'}]"
            scored.append({"ent": ent, "ah": ah, "atype": atype, "score": sc, "tlbl": tlbl, "fn": fn})

        if len(scored) < 2:
            continue
        ep_lbl = f"{shoko_ep['type']} {shoko_ep['number']} - {shoko_ep['title']} [{shoko_ep['air_date']}]" if shoko_ep else f"Ep#{shoko_eid}"
        good = [x for x in scored if x["score"] >= 45]
        bad = [x for x in scored if x["score"] < 20]

        # Case 1: Clear winner + wrong episode duplicate (e.g. BEASTARS S03E23 vs S03E22, Black Clover S01E61 vs S02E10)
        if good and bad:
            keeper = max(good, key=lambda x: x["score"])
            k_ep0 = (keeper["ah"].get("episodes") or [{}])[0] if keeper["atype"] == "sonarr" else {}
            shoko_dt = parser.parse_date(shoko_ep.get("air_date")) if shoko_ep else None
            for b in bad:
                orig = b["ah"].get("original_file_path") or b["fn"]
                b_ep0 = (b["ah"].get("episodes") or [{}])[0] if b["atype"] == "sonarr" else {}
                b_is_s00_alt = False
                if b["atype"] == "sonarr" and keeper["atype"] == "sonarr" and int(b_ep0.get("season") or 0) == 0 and int(k_ep0.get("season") or 0) > 0:
                    b_dt = parser.parse_date(b_ep0.get("air_date"))
                    near_dt = bool(b_dt and shoko_dt and abs((b_dt - shoko_dt).days) <= 3)
                    alt_kw = bool(re.search(r"\b(open\s+matte|version|edition|cut|deculture|broadcast|uncut|extended|director|pre-?air|preview|recap|episode\s+\d+)\b", b_ep0.get("title") or "", re.I))
                    b_is_s00_alt = near_dt or alt_kw
                sev = "warn" if b_is_s00_alt else "blatant"
                rsn = (
                    f"Possible S00 Alternate Cut / Special: {keeper['tlbl']} already holds {ep_lbl}, and this S00 special ({b['tlbl']}) links to the same AniDB episode. Dismiss/Ignore if this alternate version is intentional."
                    if b_is_s00_alt else
                    f"Wrong Duplicate Episode! Valid copy already exists at {keeper['tlbl']} ({keeper['fn'][:85]}); this slot actually holds {ep_lbl}. Delete, Blocklist & Re-search this slot!"
                )
                hits.append({
                    "audit_key": f"hash:{b['atype']}:{b['ah']['arr_file_id']}",
                    "stage": "post_hash", "arr_type": b["atype"], "severity": sev,
                    "title": b["ah"].get("title") or b["fn"],
                    "target_label": b["tlbl"],
                    "actual_label": f"Shoko ED2K: {shoko_series_name} (AniDB #{shoko_aid}) | {ep_lbl} || Pre-import: {orig}",
                    "reason": rsn,
                    "arr_file_id": int(b["ah"]["arr_file_id"]), "shoko_file_id": b["ent"]["fid"],
                })
        # Case 2: Cross-App Valid Duplicate (e.g. Sonarr S00 movie vs Radarr movie)
        elif len(good) >= 2 and {x["atype"] for x in good} == {"sonarr", "radarr"}:
            s_copy = next(x for x in good if x["atype"] == "sonarr")
            r_copy = next(x for x in good if x["atype"] == "radarr")
            hits.append({
                "audit_key": f"dupx:sonarr:{s_copy['ah']['arr_file_id']}",
                "stage": "dup_cross_app", "arr_type": "sonarr", "severity": "warn",
                "title": s_copy["ah"].get("title") or s_copy["fn"],
                "target_label": s_copy["tlbl"],
                "actual_label": f"Also in Radarr: {r_copy['fn']} || Shoko: {shoko_series_name} (AniDB #{shoko_aid}) | {ep_lbl}",
                "reason": f"Cross-App Duplicate: both Sonarr ({s_copy['tlbl']}) and Radarr ({r_copy['fn'][:85]}) have valid copies of this movie/special. Use 'Delete & Unmonitor' on Sonarr S00 (or delete the Radarr copy manually).",
                "arr_file_id": int(s_copy["ah"]["arr_file_id"]), "shoko_file_id": s_copy["ent"]["fid"],
            })
        # Case 3: Multiple valid copies inside the same app
        elif len(good) >= 2:
            is_complete_movie_split = False
            if shoko_ep and parser.norm_title(shoko_ep.get("title") or "") == "complete movie" and all(x["atype"] == "sonarr" for x in good):
                slots = {(int(((x["ah"].get("episodes") or [{}])[0]).get("season") or 0), int(((x["ah"].get("episodes") or [{}])[0]).get("episode") or 0)) for x in good}
                # the parts in one season, plus at most the full film in Specials (Burn the Witch: S01E01-03 are the
                # three parts of AniDB's 'Complete Movie' and S00E02 is the film cut of all three)
                regular = {s for s, _ in slots if s > 0}
                if len(slots) == len(good) and len(regular) <= 1 and sum(1 for s, _ in slots if s == 0) <= 1:
                    is_complete_movie_split = True
            if not is_complete_movie_split:
                # Best slot match first (Violet Evergarden: S01E13 must beat a bigger S00 movie file), then size
                _origin = evidence.origin_of([x["fn"] for x in good])
                good.sort(key=lambda x: (x["score"], evidence.audio_rank(x["fn"], _origin), evidence.quality_rank(x["fn"]), x["ent"].get("size") or 0), reverse=True)
                keeper = good[0]
                for extra in good[1:]:
                    same_slot = extra["tlbl"].split(" - ")[0] == keeper["tlbl"].split(" - ")[0]
                    why = (f"Duplicate files linked to same Shoko episode ({ep_lbl}): keeping the better copy {keeper['fn'][:80]}; this copy ({extra['fn'][:60]}) can be deleted."
                           if same_slot else
                           f"Two different slots hold {ep_lbl}: {keeper['tlbl']} matches it best (score {keeper['score']} vs {extra['score']}). This slot ({extra['tlbl']}) likely holds the wrong file; verify before deleting. (kept copy: Shoko file #{keeper['ent']['fid']})")
                    hits.append({
                        "audit_key": f"dups:{extra['atype']}:{extra['ah']['arr_file_id']}",
                        "stage": "dup_same", "arr_type": extra["atype"], "severity": "warn",
                        "title": extra["ah"].get("title") or extra["fn"],
                        "target_label": extra["tlbl"],
                        "actual_label": f"Duplicate of: {keeper['fn']} || Shoko: {shoko_series_name} (AniDB #{shoko_aid}) | {ep_lbl}",
                        "reason": why,
                        "arr_file_id": int(extra["ah"]["arr_file_id"]), "shoko_file_id": extra["ent"]["fid"],
                    })
    return hits


def _collect_shoko_file_into_ep_groups(f, ep_groups, seen_pairs):
    fid = int(f["ID"])
    fsize = int(f.get("Size") or 0)
    locs = f.get("Locations") or []
    for sblk in (f.get("SeriesIDs") or []):
        sm = sblk.get("SeriesID") or {}
        shoko_sid, shoko_aid = sm.get("ID"), sm.get("AniDB")
        tmov = [int(x) for x in ((sm.get("TMDB") or {}).get("Movie") or []) if str(x).isdigit()]
        if not shoko_sid:
            continue
        for ep in _primary_xrefs(sblk.get("EpisodeIDs")):
            if not ep.get("ID"):
                continue
            gkey = (int(shoko_sid), int(ep["ID"]))
            for loc in locs:
                rp = loc.get("RelativePath") or loc.get("AbsolutePath") or ""
                if not rp:
                    continue
                pk = (gkey, fid, rp)
                if pk in seen_pairs:
                    continue
                seen_pairs.add(pk)
                ep_groups.setdefault(gkey, []).append({"fid": fid, "rel_path": rp, "anidb_id": shoko_aid, "tmdb_movies": tmov, "size": fsize})


def _fetch_shoko_duplicate_groups():
    # Query Shoko 6 native Duplicate Hash (include_only=Duplicates) + Multi-Release (ReleaseManagement/Series)
    ep_groups, seen_pairs, hash_dups, rm_series = {}, set(), 0, 0
    try:
        page = 1
        while True:
            qs = urllib.parse.urlencode([("include_only", "Duplicates"), ("include", "XRefs"), ("include", "AbsolutePaths"), ("pageSize", 200), ("page", page)])
            data = http_pool.shoko_req("GET", f"/api/v3/File?{qs}", timeout=30)
            batch = data.get("List", []) if isinstance(data, dict) else (data or [])
            if not batch:
                break
            hash_dups += len(batch)
            for f in batch:
                _collect_shoko_file_into_ep_groups(f, ep_groups, seen_pairs)
            total = data.get("Total", hash_dups) if isinstance(data, dict) else hash_dups
            if hash_dups >= total or len(batch) < 200:
                break
            page += 1
    except Exception as e:
        print(f"[WARN] Shoko native duplicate-hash fetch failed: {e}")

    try:
        sids, page = set(), 1
        while True:
            rm = http_pool.shoko_req("GET", f"/api/v3/ReleaseManagement/Series?pageSize=200&page={page}", timeout=20)
            lst = rm.get("List", []) if isinstance(rm, dict) else (rm or [])
            if not lst:
                break
            for item in lst:
                sid = item.get("SeriesID") or item.get("ID") or (item.get("IDs") or {}).get("ID")
                if sid:
                    sids.add(int(sid))
            total = rm.get("Total", len(sids)) if isinstance(rm, dict) else len(sids)
            if len(sids) >= total or len(lst) < 200:
                break
            page += 1
        rm_series = len(sids)
        for sid in sorted(sids):
            sp = 1
            while True:
                qs = urllib.parse.urlencode([("include", "XRefs"), ("include", "AbsolutePaths"), ("pageSize", 200), ("page", sp)])
                fdata = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/File?{qs}", timeout=20)
                fbatch = fdata.get("List", []) if isinstance(fdata, dict) else (fdata or [])
                if not fbatch:
                    break
                for f in fbatch:
                    _collect_shoko_file_into_ep_groups(f, ep_groups, seen_pairs)
                if len(fbatch) < 200:
                    break
                sp += 1
    except Exception as e:
        print(f"[WARN] Shoko ReleaseManagement duplicate fetch skipped: {e}")

    return ep_groups, hash_dups, rm_series


def reopen_suspect_alt_order():
    # Re-open ALT_ORDER rows with red flags (Radarr movies, duplicates, exact remap slots, or >=365d gaps)
    reopen_keys, show_keys = [], set()
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT audit_key, arr_type, title, reason FROM arr_audits WHERE status='alt_order'").fetchall()]
        for r in rows:
            rsn = r.get("reason") or ""
            gaps = [int(m) for m in re.findall(r"(\d+)d gap", rsn)]
            if r["arr_type"] == "radarr" or "Exact ED2K duplicate" in rsn or "Wrong Duplicate Episode" in rsn or "Actually belongs in Sonarr S" in rsn or (gaps and max(gaps) >= 365):
                reopen_keys.append((r["audit_key"],))
                show_keys.add((f"{r['arr_type']}|{r['title']}",))
        if reopen_keys:
            c.executemany("UPDATE arr_audits SET status='open', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", reopen_keys)
            c.executemany("DELETE FROM ai_tasks WHERE task_key=?", list(show_keys))
    return len(reopen_keys), len(show_keys)


def run_arr_audit(full_library=False, arr_idx=None, cache=None):
    if not config.audit_lock.acquire(blocking=False):
        return False, "Audit already running"
    try:
        was_running = config.get_state_snapshot().get("running")
        if not was_running:
            config.set_state(running=True, stage="audit_full" if full_library else "audit_recent", cur=0, total=0, sub="Checking Sonarr/Radarr queues...", op_started=time.time(), progress="Auditing Sonarr/Radarr queues (Stage 1 Pre-Rename & Stuck Queue)...")

        q_flag, q_bl, q_stuck = scan_arr_queues()
        mappings.MAPPINGS.refresh_if_needed()
        mapping_idx = mappings.MAPPINGS
        arr_idx = arr_idx or clients.ArrIndex(load_history=(not full_library))
        cache = cache or clients.ScanCache(max_entries=3000 if full_library else 0)
        ignored_titles = _ignored_audit_titles()

        checked, found = 0, 0
        seen_hash_keys = set()

        if full_library:
            page = 1
            ep_groups = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                while True:
                    qs = urllib.parse.urlencode([("include", "XRefs"), ("include", "AbsolutePaths"), ("pageSize", 250), ("page", page)])
                    data = http_pool.shoko_req("GET", f"/api/v3/File?{qs}", timeout=45)
                    batch = data.get("List", []) if isinstance(data, dict) else (data or [])
                    if not batch:
                        break
                    for f in batch:
                        fid = int(f["ID"])
                        fsize = int(f.get("Size") or 0)
                        locs = f.get("Locations") or []
                        for sblk in (f.get("SeriesIDs") or []):
                            sm = sblk.get("SeriesID") or {}
                            shoko_sid, shoko_aid = sm.get("ID"), sm.get("AniDB")
                            tmov = [int(x) for x in ((sm.get("TMDB") or {}).get("Movie") or []) if str(x).isdigit()]
                            if not shoko_sid:
                                continue
                            for ep in _primary_xrefs(sblk.get("EpisodeIDs")):
                                if not ep.get("ID"):
                                    continue
                                gkey = (int(shoko_sid), int(ep["ID"]))
                                for loc in locs:
                                    rp = loc.get("RelativePath") or loc.get("AbsolutePath") or ""
                                    if rp:
                                        ep_groups.setdefault(gkey, []).append({"fid": fid, "rel_path": rp, "anidb_id": shoko_aid, "tmdb_movies": tmov, "size": fsize})
                    for res_list in pool.map(lambda f: _audit_single_shoko_file_vs_arr(f, arr_idx, mapping_idx, cache, ignored_titles), batch):
                        checked += 1
                        for res in res_list:
                            seen_hash_keys.add(res["audit_key"])
                            if upsert_arr_audit(**res):
                                found += 1
                    total = data.get("Total", checked) if isinstance(data, dict) else checked
                    config.set_state(stage="audit_full", cur=checked, total=total, sub=f"Page {page} (4x parallel) • {found} mismatch(es) found", progress=f"Full *Arr Audit: {checked:,} / {total:,} files ({found} issue(s))")
                    if checked >= total or len(batch) < 250:
                        break
                    if page % 5 == 0:
                        gc.collect()
                    page += 1
            # Evaluate Duplicate Episodes & Duplicate Hashes across entire library
            dup_hits = _audit_duplicate_episode_groups(ep_groups, arr_idx, mapping_idx, cache, ignored_titles)
            del ep_groups
            for d in dup_hits:
                seen_hash_keys.add(d["audit_key"])
                if upsert_arr_audit(**d):
                    found += 1
            with db.db_conn() as c:
                open_h = c.execute("SELECT audit_key FROM arr_audits WHERE stage IN ('post_hash','dup_cross_app','dup_same') AND status='open'").fetchall()
                stale = [(r["audit_key"],) for r in open_h if r["audit_key"] not in seen_hash_keys]
                if stale:
                    c.executemany("DELETE FROM arr_audits WHERE audit_key=?", stale)
        else:
            if not was_running:
                config.set_state(progress="Auditing recent Sonarr/Radarr imports against Shoko ED2K hashes...")
            recent_fnames = []
            for atype, limit in (("sonarr", 50), ("radarr", 25)):
                try:
                    if (atype == "sonarr" and not config.ANIME_SONARR_URL) or (atype == "radarr" and not config.ANIME_RADARR_URL):
                        continue
                    hraw = http_pool.arr_req(atype, "GET", f"/api/v3/history?page=1&pageSize={limit}&eventType=3&sortKey=date&sortDirection=descending", timeout=30)
                    recs = hraw.get("records", []) if isinstance(hraw, dict) else (hraw or [])
                    for r in recs:
                        if str(r.get("eventType") or "").lower() not in ("downloadfolderimported", "3"):
                            continue
                        imp = ((r.get("data") or {}).get("importedPath") or "").replace("\\", "/")
                        bn = os.path.basename(imp) if imp else ""
                        if bn and bn.lower() not in {x.lower() for x in recent_fnames}:
                            recent_fnames.append(bn)
                except Exception as e:
                    print(f"[WARN] Recent {atype} history audit fetch failed: {e}")

            # imports Shoko had not hashed or linked yet are checked again on later runs (3 days): a 26-file pack
            # fell out of the last 50 imports before Shoko linked it, and 16 wrong-show Mazinger files went unseen
            try:
                pending = json.loads(db.get_setting("audit_unlinked", "{}") or "{}")
            except Exception:
                pending = {}
            now_t = time.time()
            pending = {k: v for k, v in pending.items() if now_t - float(v) < 3 * 86400}
            first_seen = {bn: now_t for bn in recent_fnames[:60]}
            fnames = recent_fnames[:60] + [k for k in sorted(pending, key=pending.get) if k.lower() not in {x.lower() for x in recent_fnames[:60]}][:200]
            for bn in fnames:
                try:
                    res = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(bn, safe='')}", timeout=10)
                    items = res.get("List", []) if isinstance(res, dict) else (res or [])
                    linked = False
                    for it in items[:2]:
                        full_f = http_pool.shoko_req("GET", f"/api/v3/File/{int(it['ID'])}?include=XRefs&include=AbsolutePaths", timeout=10)
                        checked += 1
                        linked = linked or bool(full_f.get("SeriesIDs"))
                        for aud in _audit_single_shoko_file_vs_arr(full_f, arr_idx, mapping_idx, cache, ignored_titles):
                            if upsert_arr_audit(**aud):
                                found += 1
                    if linked:
                        pending.pop(bn, None)
                    elif bn not in pending:
                        pending[bn] = first_seen.get(bn, now_t)
                except Exception:
                    pass
            try:
                db.set_setting("audit_unlinked", json.dumps(dict(sorted(pending.items(), key=lambda kv: kv[1])[-500:])))
            except Exception:
                pass

            try:
                if not was_running:
                    config.set_state(progress="Checking Shoko native Duplicate Files & Release Management lists...")
                dup_ep_groups, n_hdup, n_rms = _fetch_shoko_duplicate_groups()
                dup_hits = _audit_duplicate_episode_groups(dup_ep_groups, arr_idx, mapping_idx, cache, ignored_titles)
                dup_keys = set()
                for d in dup_hits:
                    dup_keys.add(d["audit_key"])
                    if upsert_arr_audit(**d):
                        found += 1
                with db.db_conn() as c:
                    open_dups = c.execute("SELECT audit_key FROM arr_audits WHERE stage IN ('dup_cross_app','dup_same') AND status='open'").fetchall()
                    stale_dups = [(r["audit_key"],) for r in open_dups if r["audit_key"] not in dup_keys]
                    if stale_dups:
                        c.executemany("DELETE FROM arr_audits WHERE audit_key=?", stale_dups)
            except Exception as e:
                print(f"[WARN] Shoko native duplicate audit failed: {e}")

        msg = f"Arr Audit ({'Full' if full_library else 'Queue+Recent'}): {q_flag} bad grab(s)" + (f" ({q_bl} auto-blocklisted)" if q_bl else "") + (f", {q_stuck} stuck" if q_stuck else "") + f", {found} hash mismatch(es) across {checked:,} file(s)"
        if not was_running:
            config.set_state(progress=msg)
        print(f"[ARR-AUDIT] {msg}")
        config.diag_log("AUDIT", msg)
        return True, msg
    except Exception as e:
        print(f"[WARN] run_arr_audit failed: {e}")
        return False, f"Audit error: {e}"
    finally:
        if not config.scan_lock.locked():
            config.set_state(running=False, stage="", cur=0, total=0, sub="", op_started=0.0)
        config.audit_lock.release()
