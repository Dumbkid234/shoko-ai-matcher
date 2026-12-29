"""Specials that are an anime of their own on AniDB. TheTVDB files the 'El-Hazard: The Magnificent World' OVA as specials 5-11
of another show, called 'Seventh Night: The World of Endless Adventure'; releases carry the OVA's own name and count from 1.
So each such entry is searched by its own titles, taken as a pack or one by one, and its files go to the specials they are."""
import contextlib
import difflib
import json
import os
import re
import time
import urllib.parse

from . import arrs, config, db, http_pool, parser, speclinks

ENTRIES_PER_RUN = 40     # AniDB entries searched per run
PUSHES_PER_RUN = 40
RULES = "10.189"
TITLES_PER_ENTRY = 2     # names searched per entry
WAIT_DAYS = 14           # out this long before any version is taken
_KIND = re.compile(r"\b(?:ovas?|oads?|onas?|specials?|sp|movie|the movie)\b", re.I)
_PACK = re.compile(r"\b(?:complete|batch|collection|box|pack|series|ovas|all episodes|episodes)\b", re.I)
# groups that release without subtitles (your profile scores them -10000 too), and posts that say their subtitles aren't English
_NO_SUBS = re.compile(r"\b(?:Moozzi2|ReinForce|Snow-?Raws|Ohys-?Raws|Leopard-?Raws|IrizaRaws|UCCUSS|(?<!erai-)(?<!erai )raws?)\b|\bnon[\W_]*eng(?:lish)?\b", re.I)
_LATIN = re.compile(r"^[\x20-\x7e\u00c0-\u024f\u2010-\u2027\u00b7~]+$")


def _table(c):
    c.execute("CREATE TABLE IF NOT EXISTS ova_grabs (name TEXT PRIMARY KEY, anidb_id INTEGER, series_id INTEGER, episodes TEXT, total INTEGER, at INTEGER)")


def _sent_as(download_id):
    """The name a download was sent under: a torrent shows its own name in the queue ('Tonikaku Kawaii Joshikou-hen S01 ...'),
    Sonarr's grab record keeps the one it was sent with"""
    def _get():
        h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?downloadId={urllib.parse.quote(str(download_id))}&eventType=1&pageSize=5", timeout=30) or {}
        return next((r.get("sourceTitle") for r in (h.get("records") if isinstance(h, dict) else h) or [] if r.get("sourceTitle")), "")
    try:
        return config.ttl_cached(f"ova_sent:{download_id}", 3600, _get)
    except Exception:
        return ""


def grab_for(title, download_id=None):
    """What a download was sent for by this module, or None. -> {anidb_id, series_id, episodes: {number: Sonarr episode id}, total}"""
    try:
        with db.db_conn() as c:
            _table(c)
            if not c.execute("SELECT 1 FROM ova_grabs LIMIT 1").fetchone():
                return None
            find = lambda t: c.execute("SELECT * FROM ova_grabs WHERE name=?", (parser.norm_title(t),)).fetchone() if t else None
            r = find(title)
        if not r and download_id:
            sent = _sent_as(download_id)
            with db.db_conn() as c:
                r = c.execute("SELECT * FROM ova_grabs WHERE name=?", (parser.norm_title(sent),)).fetchone() if sent else None
    except Exception:
        return None
    return dict(r, episodes={int(k): int(v) for k, v in json.loads(r["episodes"]).items()}) if r else None


def entries(wanted, now):
    """The missing specials by AniDB entry. -> {(entry, series id): {number in the entry: Sonarr episode}}"""
    from . import mappings
    mappings.MAPPINGS.refresh_if_needed()
    out, old = {}, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - WAIT_DAYS * 86400))
    for kind, e in wanted:
        if kind != "missing" or int(e.get("seasonNumber") or 0) or not e.get("monitored") or not "" < str(e.get("airDateUtc") or "") <= old:
            continue
        hits = mappings.MAPPINGS.resolve_episode(tvdb_id=(e.get("series") or {}).get("tvdbId"), season=0, episode=int(e["episodeNumber"]), media_type="show") or []
        hits = [h for h in hits if speclinks.fits_length(h[0], e.get("runtime"))]
        if not hits:
            known = speclinks.entry_of((e.get("series") or {}).get("tvdbId"), e["episodeNumber"])
            hits = [(known[0], "Episode", [known[1]])] if known else []
        if len(hits) == 1 and hits[0][1] == "Episode" and len(hits[0][2]) == 1:
            out.setdefault((int(hits[0][0]), int(e["seriesId"])), {})[int(hits[0][2][0])] = e
    return out


def held(aid):
    """Numbers of the entry's episodes that have a file on disk, in any app's folder"""
    try:
        sid = int(http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}/Series", timeout=20)["IDs"]["ID"])
        eps = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/Episode?pageSize=0&includeMissing=true&includeDataFrom=AniDB&includeFiles=true", timeout=60).get("List") or []
    except Exception:
        return set()
    out = set()
    for y in eps:
        a = y.get("AniDB") or {}
        if a.get("Type") in ("Episode", "Normal") and any(l.get("IsAccessible") for f in y.get("Files") or [] for l in f.get("Locations") or []):
            out.add(int(a.get("EpisodeNumber") or 0))
    return out


def names(aid):
    """-> (the entry from the offline database or {}, its titles in Latin letters, main one first)"""
    from . import animedb
    e = animedb.by_id(anidb_id=aid) or {}
    found = [e.get("title") or ""] + list(e.get("synonyms") or [])
    try:
        a = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(aid)}", timeout=15) or {}
        e.setdefault("episodes", a.get("EpisodeCount"))
        ts = [t for t in a.get("Titles") or [] if t.get("Language") in ("x-jat", "en")]
        e["known"] = {parser.norm_title(t["Name"]) for t in ts}   # English or Japanese: a synonym can be Italian
        found = [a.get("Title") or ""] + [t["Name"] for t in ts if t.get("Type") in ("Main", "Official")] + found + [t["Name"] for t in ts]
    except Exception:
        pass
    seen, out = set(), []
    for t in found:
        n = parser.norm_title(t)
        if t and _LATIN.match(t) and n and n not in seen:
            seen.add(n)
            out.append(t)
    return e, out


def own_names(aid, titles, show_names, show_year=0):
    """The normalised titles nothing else has: not the show's own name, no other anime's title or synonym ('Future Diary' is
    the OVA's title and the TV show's), and long enough to mean something. -> set"""
    from . import animedb
    show = {parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in show_names}
    out, year = set(), int((animedb.by_id(anidb_id=aid) or {}).get("year") or 0)
    # the offline database has some anime twice, once without an AniDB number: the same year is the same anime
    other = lambda h: int(h.get("anidb_id") or 0) != int(aid) and not (not h.get("anidb_id") and year and int(h.get("year") or 0) == year)
    for t in titles:
        n = parser.norm_title(t)
        y = re.search(r"^(.+) ((?:19|20)\d\d)$", n)
        if n in show or len(n) < 8 or len(n.split()) < 2 or (y and y.group(1) in show and (not show_year or int(y.group(2)) == int(show_year))):
            continue   # 'Haikyuu 2014' is the TV show, 'Drifters 2017' isn't the 2016 one
        # 'Magi: Sinbad no Bouken' is the OVA of 2014 and, as 'Magi: Sinbad no Bouken (TV)', the show of 2016
        if any(other(h) for x in (t, f"{t} (TV)", f"{t} TV") for h in animedb.lookup_title(x, limit=8)):
            continue
        out.add(n)
    return out


def sibling_titles(aid, tvdb):
    """Every title of the show's other AniDB entries: none of them is this entry's own"""
    from . import mappings
    out = []
    for other in [a for a in mappings.MAPPINGS.lookup(tvdb_id=tvdb, media_type="show") or [] if int(a) != int(aid)][:12]:
        try:
            a = config.ttl_cached(f"anidb_titles:{int(other)}", 86400, lambda o=other: http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(o)}", timeout=15) or {})
            out += [a.get("Title") or ""] + [t.get("Name") or "" for t in a.get("Titles") or []]
        except Exception:
            continue
    return out


def _canon(n):
    """OVA, OVAs and OAD are one word: 'Food Wars! OVAs' is posted as 'Shokugeki no Souma OVA' and AniDB says 'OAD'"""
    return re.sub(r"\s+", " ", re.sub(r"\bthe\b", " ", re.sub(r"\b(?:ovas?|oads?)\b", "ova", n))).strip()


def _is_own(name, own):
    """The name is one of the entry's own, give or take a letter in a longer word ('Hoozuki'/'Hozuki', 'IDOLMSTER'/'Idolmaster').
    Numbers and short words ('II') have to be the same. -> bool"""
    if not name:
        return False
    a = _canon(name).split()
    for o in own:
        b = _canon(o).split()
        if a == b:
            return True
        if len(a) == len(b) >= 2 and sum(x != y for x, y in zip(a, b)) <= 2 and all(
                x == y or (min(len(x), len(y)) >= 4 and x.isalpha() and y.isalpha() and difflib.SequenceMatcher(None, x, y).ratio() >= 0.88) for x, y in zip(a, b)):
            return True
    return False


def _open_numbers(t):
    """'Ah! My Goddess OVA [03] aac' -> 'Ah! My Goddess OVA 03 aac': a bracket that holds only an episode number or range"""
    return re.sub(r"\[(\d{1,3}(?:v\d)?(?:\s*[-~]\s*\d{1,3})?)\]", r" \1 ", str(t or ""))


def _plain(t):
    """What Prowlarr and uploaders put into a name: BakaBT's 'Long Goodbye  Season 1 (BD 1080p)', Nyaa's 'Creamy Mami S01  - The
    Long Goodbye', '(BD 720p) [8465C3E3]-Chamele0n'"""
    t = re.sub(r"\bS01\s{2,}(?=-\s)", " ", str(t or "").replace("\u00bd", " 1/2"))
    t = re.sub(r"\s+Season 1\b(?=\s*(?:[(\[|]|$))", " ", t)
    return re.sub(r"\]-[A-Za-z0-9]{2,20}(\.mkv)?\s*$", r"]\1", t)


def _name_of(t):
    """The name in front of numbers and tags, normalised"""
    from . import hunter
    t = _plain(t)
    flat = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(t or "")).replace("_", " ")
    flat = re.sub(r"\.(?:mkv|mp4|avi|ogm)\b.*$", "", flat, flags=re.I)
    flat = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", flat)
    flat = re.split(r"\b(?:S\d{1,2}(?:E\d+)?|\d{3,4}p|BD(?:Rip)?|Blu-?ray|DVD(?:Rip)?|WEB(?:-?DL|Rip)?|HDTV|x26[45]|HEVC)\b", flat, maxsplit=1, flags=re.I)[0]
    rng = hunter._episode_range(flat)
    if rng:
        flat = re.split(r"(?<!\d)0*%d\s*(?:-|~|to)\s*0*%d(?!\d)" % rng, flat, maxsplit=1)[0]
    flat = re.sub(r"\b(?:episodes?|ep|vol(?:ume)?|complete|batch|collection)\b\.?\s*$", " ", flat.strip(" -~"), flags=re.I)
    return parser.norm_title(flat.strip(" -~"))


def heading(eps, show):
    """What three or more specials' titles all start with, behind the show's name. -> title or None"""
    heads = {str(t or "").split(":")[0].strip() for t in eps}
    h = next(iter(heads)) if len(heads) == 1 and len(eps) >= 3 and all(":" in str(t) for t in eps) else ""
    show = re.sub(r"\s*\(\d{4}\)\s*$", "", show or "")
    if len(re.sub(r"\W|\d", "", h)) < 8 or parser.norm_title(h) == parser.norm_title(show):
        return None
    return h if parser.norm_title(h).startswith(parser.norm_title(show)) else f"{show} {h}"


def twin_years(aid, titles):
    """The years of other anime with one of these titles: 'Magi: Sinbad no Bouken' is the OVA of 2014 and the TV show of 2016"""
    from . import animedb
    return {int(h.get("year") or 0) for t in titles for x in (t, f"{t} (TV)", f"{t} TV") for h in animedb.lookup_title(x, limit=8) if int(h.get("anidb_id") or 0) != int(aid)} - {0}


def generic(own, show_names):
    """Which of the entry's own names are only the show's name and 'OVA': the show may have several of those"""
    shows = {parser.norm_title(re.sub(r"\s*\(\d{4}\)\s*$", "", x or "")) for x in show_names}
    return {n for n in own if re.sub(r"\s+", " ", _KIND.sub(" ", n)).strip() in shows}


def numbers(t, own, total, years=(), plain=()):
    """plain: names that say only 'the show's OVA' (generic()). A number in such a name counts all the show's OVAs: 'One Punch
    Man-OAD.1' is the first of six shorts, not the one-episode OVA 'Road to Hero'.
    (first, last) episode of the entry a release holds, when its name is one of the entry's own; else None"""
    from . import hunter
    t = _plain(_open_numbers(t))
    n = _name_of(t)
    named = {y for o in own for y in hunter._RE_YEAR.findall(o)}   # 'Macross Flash Back 2012' came out in 1987
    if any(all(abs(int(y) - z) > 1 for z in years) for y in hunter._RE_YEAR.findall(re.sub(r"\b\d{3,4}x\d{3,4}\b", " ", t or "")) if y not in named) and years:
        return None
    # an episode number anywhere counts: '... S01 1080p CR WEB-DL [1/9] - "...S01E02.Part.2..."' is the second
    m = re.search(r"\bS(\d{1,2})E(\d+)\b", t or "", re.I) or re.search(r"\bS(\d{1,2})(?:E(\d+))?\b", t or "", re.I)
    if m and int(m.group(1)) > 1 or re.search(r"\bS1\b", t):   # Prowlarr puts in 'S01'; 'S1' is the uploader's word for the season
        return None
    forms = [(n, None)]
    # '1973 Mazinger Z Tai Devilman', 'Special Edition IV The Cost of Freedom 2007'
    bare_year = " ".join(w for w in n.split() if not (w.isdigit() and int(w) in years and w not in named))
    # 'Demon Slayer (Kimetsu no Yaiba) - Tsuzumi Mansion Arc'
    inside = _name_of(re.sub(r"\(([^()]{6,40})\)(?=\s*-\s)", r" \1 ", t))
    # 'Baki Season 1 (2016) | Baki OVA: Most Evil Death Row Convicts Special Anime (WEB 480p)'
    sides = [_name_of(x) for x in re.sub(r"\[[^\]]*\]", " ", t).split("|")] if t.count("|") == 1 else []
    forms += [(x, None) for x in [bare_year, inside] + sides if x and x != n]
    k = re.match(r"^(.*\S)\s+(?:ep(?:isode)? ?)?0*(\d{1,3})(?: ?v\d)?$", n)
    if k:
        forms.append((k.group(1), int(k.group(2))))
    for name, no in forms:
        bare = re.sub(r"\s+", " ", _KIND.sub(" ", name)).strip()
        if not _is_own(name, own) and not _is_own(bare, own):
            continue
        flat = re.sub(r"\[[^\]]*\]", " ", t or "")
        rng = hunter._episode_range(flat)
        if rng:
            return rng if rng[1] <= total else None
        if m and m.group(2):
            no = int(m.group(2))
        if no is not None:
            if total == 1 and _is_own(name if _is_own(name, own) else bare, plain):
                return None
            return (no, no) if 0 < no <= total else None
        return (1, total)
    return None


_RE_PROVED = re.compile(r"\(AniDB #(\d+)\).*\|\| Pre-import: (.*)$", re.S)
_flat = lambda t: re.sub(r"[\W_]+", "", os.path.splitext(str(t))[0].lower())


def proved_files():
    """Files a hash has already proved to be something else than they were fetched for. -> {CRC or file name: AniDB id}"""
    from . import hunter
    out = {}
    with db.db_conn() as c:
        for (label,) in c.execute("SELECT actual_label FROM arr_audits WHERE stage='post_hash' AND actual_label LIKE '%Pre-import:%'").fetchall():
            m = _RE_PROVED.search(label or "")
            if m:
                f = m.group(2).replace("\\", "/").rsplit("/", 1)[-1]
                for k in ["crc:" + x.upper() for x in hunter._RE_CRC.findall(f)] + [_flat(f)]:
                    out[k] = int(m.group(1))
    return out


def proved_other(t, aid, proved):
    """This very file was fetched before and is another anime's: '[Kami Translation] Magi - Sinbad no Bouken - 01 [7B455E39]' is
    the 2016 series' first episode, and came again as the OVA of 2014 for another show. -> bool"""
    from . import hunter
    t = re.sub(r"\.(?:mkv|mp4|avi)$", "", str(t or ""), flags=re.I)
    return any(proved.get(k, aid) != aid for k in ["crc:" + x.upper() for x in hunter._RE_CRC.findall(t)] + [_flat(t + ".mkv")])


def _by_year(t, own):
    """Only the year tells the name from the show's: 'Kill Me Baby (2013)', and nothing says OVA. -> bool"""
    n = _name_of(t)
    return bool(re.search(r" (?:19|20)\d\d$", n)) and n in own and not _KIND.search(t)


def pick(res, own, total, missing, minutes, years, skip, plain=()):
    """Releases for the missing numbers, the ones that fill most first. -> [(release, [numbers])]"""
    from . import hunter
    cands = []
    for r in res:
        t, size = r.get("title") or "", int(r.get("size") or 0)
        if skip(t) or not (r.get("downloadUrl") or r.get("magnetUrl")) or not hunter._alive(r) or hunter._foreign_only(t) or hunter._not_a_video(t) or hunter._RE_BUNDLE.search(t):
            continue
        if re.search(r"\+\s*(?:the\s+)?(?:ovas?|oads?|specials?|movies?|sp)\b", t.replace(".", " "), re.I):
            continue   # the season with its OVAs: both count from 1 ('Air Gear + OVAs')
        if _NO_SUBS.search(t) or re.search(r"\bAV1\b", t, re.I) or hunter._RE_SUBS_ONLY.search(t):
            continue
        num = numbers(t, own, total, years, plain)
        if not num:
            continue
        if total > 1 and num == (1, total) and not hunter._episode_range(re.sub(r"\[[^\]]*\]", " ", t)) and not _PACK.search(t) and not re.search(r"\bSeason 1\b", t) and int(r.get("files") or 0) < total:
            continue   # no number and nothing that says 'pack': Sonarr would put a single file on all of them
        n = num[1] - num[0] + 1
        if _by_year(t, own) and size / 1e9 > 0.06 * minutes * n:
            continue   # 'Kill Me Baby 2013 S01' is the OVA of 2013 only at an OVA's size: this one was the TV season
        if n > 1 and hunter._one_file(t) or size < 2.5e6 * minutes * n or size / 1e9 > hunter.MAX_GB_PER_MIN * minutes * n:
            continue   # a whole-entry name on one episode's size is one unnumbered episode: nobody knows which
        res_ = re.search(r"(2160|1080|720|576|480)p", t)
        cands.append((r, num, (r.get("protocol") == "usenet" or int(r.get("seeders") or 0) >= 3, bool(hunter._RE_DUAL.search(t)),
                               min(int(res_.group(1)), 1080) if res_ else 480, int(r.get("seeders") or 0))))
    out, left = [], set(missing)
    while cands and left:
        best = max(cands, key=lambda c: (len(left & set(range(c[1][0], c[1][1] + 1))),) + c[2])
        cands.remove(best)
        got = sorted(left & set(range(best[1][0], best[1][1] + 1)))
        if not got:
            break
        out.append((best[0], got))
        left -= set(got)
    return out


@contextlib.contextmanager
def any_version(ser):
    """The show on the helper quality profile (no minimum score) while something is sent, then back on its own"""
    from . import hunter
    sid, mine = int(ser["id"]), int(ser["qualityProfileId"])
    helper = hunter._helper_profile(mine)
    keep = json.loads(db.get_setting("profile_restore", "{}") or "{}")
    if mine != helper:
        db.set_setting("profile_restore", json.dumps(dict(keep, **{str(sid): mine})))
    try:
        if mine != helper:
            http_pool.arr_req("sonarr", "PUT", "/api/v3/series/editor", payload={"seriesIds": [sid], "qualityProfileId": helper}, timeout=60)
        yield
    finally:
        hunter.restore_profiles()


def sent_name(rel, show, sps):
    """A name Sonarr reads as exactly these specials"""
    g = re.match(r"\s*\[([^\]]{2,40})\]", rel) or re.search(r"-([A-Za-z0-9]{2,20})(?:\.mkv)?\s*$", rel)
    src = next((x for x in ("BDRip", "BluRay", "WEB-DL", "WEBRip", "HDTV", "DVD") if re.search(x.replace("-", ".?"), rel, re.I)), "BluRay" if re.search(r"\bBD\b", rel) else "DVD")
    res = next(iter(re.findall(r"\b(\d{3,4}p)\b", rel)), "480p")
    return f"[{g.group(1) if g else 'Hunter'}] {show} - S00" + "".join(f"E{n:02d}" for n in sorted(sps)) + f" [{src} {res}]"


def _mark_owned(ser, where, eps, log, now):
    from . import hunter
    ids = [int(e["id"]) for e in eps]
    if hunter.partly_monitored(ser):
        return
    arrs.monitor(ids, False)
    for e in eps:
        log(f"sonarr:ep:{e['id']}", f"{ser.get('title')} S00E{int(e['episodeNumber']):02d}", now, None, "already in your library under its own name", miss=False)
    config.diag_log("SPECIALS", f"'{ser.get('title')}' specials {', '.join(str(e['episodeNumber']) for e in eps)}: already in your library ({where}); no longer looked for")


# another cut has scenes of its own: a variant you want, never 'the same episode'
_VARIANT = re.compile(r"\b(?:extended|uncut|uncensored|unrated|director|special (?:edition|version)|version|edition|cut|remaster(?:ed)?|recap)\b", re.I)


def same_regular(ep, eps, shows=()):
    """TheTVDB lists some episodes twice: 'Hellsing Ultimate VI' is a special of Hellsing and, as 'Hellsing VI', an episode of
    Hellsing Ultimate. Out on the same day, every word of the regular title in the special's, and nothing more in it than words
    of the shows' names. -> the regular episode with a file, or None"""
    split = lambda t: set(parser.norm_title(t or "").split())
    day, words, names_ = str(ep.get("airDate") or ""), split(ep.get("title")), set().union(*[split(x) for x in shows])
    if not day or _VARIANT.search(ep.get("title") or ""):
        return None
    hit = [e for e in eps if int(e.get("seasonNumber") or 0) > 0 and str(e.get("airDate") or "") == day
           and len(split(e.get("title"))) >= 2 and split(e.get("title")) <= words and words - split(e.get("title")) <= names_]
    return hit[0] if len(hit) == 1 and hit[0].get("hasFile") else None


def mark_owned(now, dry=False):
    """Before anything is searched: missing specials you have already, as a regular episode or under their own anime's name.
    They were downloaded, removed as duplicates and downloaded again. -> [(show, special, what it is)]"""
    from . import hunter
    wanted = [(k, e) for k, e in hunter._sonarr_wanted() if k == "missing" and int(e.get("seasonNumber") or 0) == 0 and e.get("monitored")]
    out, series = [], {}
    def show(sid):
        if sid not in series:
            series[sid] = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
        return series[sid]
    by_show, gone = {}, set()
    for _, e in wanted:
        by_show.setdefault(int(e["seriesId"]), []).append(e)
    everything = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []
    first = lambda t: (parser.norm_title(t or "").split() or [""])[0]
    of = lambda i: config.ttl_cached(f"ova_eps:{i}", 900, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={i}", timeout=60) or [])
    for sid, sps in by_show.items():
        me = next((x for x in everything if int(x["id"]) == sid), {})
        kin = [me] + [x for x in everything if int(x["id"]) != sid and len(first(x.get("title"))) >= 4 and first(x.get("title")) == first(me.get("title"))][:8]
        twice = []
        for e in sps:
            r = next((r for x in kin for r in [same_regular(e, of(int(x["id"])), (me.get("title"), x.get("title")))] if r), None)
            if r:
                twice.append((e, r))
        if twice and not hunter.partly_monitored(show(sid)):
            gone |= {int(e["id"]) for e, _ in twice}
            out += [(show(sid).get("title"), int(e["episodeNumber"]), f"S{int(r['seasonNumber']):02d}E{int(r['episodeNumber']):02d}") for e, r in twice]
            if not dry:
                _mark_owned(show(sid), "the same episode in a season", [e for e, _ in twice], hunter._log, now)
    for (aid, sid), eps in entries(wanted, now).items():
        have = config.ttl_cached(f"ova_held:{aid}", 3 * 3600, lambda a=aid: held(a))
        mine = [e for n, e in eps.items() if n in have and int(e["id"]) not in gone and not _VARIANT.search(e.get("title") or "")]
        if mine and not hunter.partly_monitored(show(sid)):
            out += [(show(sid).get("title"), int(e["episodeNumber"]), f"AniDB {aid}") for e in mine]
            if not dry:
                _mark_owned(show(sid), f"AniDB {aid}", mine, hunter._log, now)
    return out


def fill(now, report, dry=False):
    """One round. -> [(show, entry title, {release: numbers} or reason)]"""
    from . import hunter
    if not dry and (db.get_setting("hunt_fill_any", "true").lower() != "true" or config.HUNT_DRY_RUN or not hunter.restore_profiles()):
        return []
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}
    queued = {int(x["episodeId"]) for x in q.get("records") or [] if x.get("episodeId")}
    todo = {k: {n: e for n, e in v.items() if int(e["id"]) not in queued} for k, v in entries(hunter._sonarr_wanted(), now).items()}
    if not dry and db.get_setting("hunt_ova_rules", "") != RULES:   # names are read better now: all are worth another look
        with db.db_conn() as c:
            c.execute("UPDATE hunt_log SET last_hunt=0, misses=0 WHERE item_key LIKE 'sonarr:ova:%' AND result LIKE 'nothing usable%'")
        db.set_setting("hunt_ova_rules", RULES)
    rows = hunter._log_rows()
    order = sorted((k for k in todo if todo[k] and (dry or hunter._due(f"sonarr:ova:{k[0]}", now, missing=True, rows=rows))),
                   key=lambda k: (int(rows[f"sonarr:ova:{k[0]}"]["last_hunt"] or 0) if f"sonarr:ova:{k[0]}" in rows else 0, -len(todo[k])))
    out, searched, sent = [], 0, 0
    for aid, sid in order:
        if searched >= ENTRIES_PER_RUN or sent >= PUSHES_PER_RUN:
            break
        eps, key = todo[(aid, sid)], f"sonarr:ova:{aid}"
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{sid}", timeout=30) or {}
        have = held(aid)
        own_already = [e for n, e in eps.items() if n in have and not _VARIANT.search(e.get("title") or "")]
        if own_already:
            if not dry:
                _mark_owned(ser, f"AniDB {aid}", own_already, hunter._log, now)
            out.append((ser.get("title"), aid, f"owned: {sorted(n for n in eps if n in have)}"))
            eps = {n: e for n, e in eps.items() if n not in have}
        if not eps or hunter._language_gated("sonarr", ser.get("qualityProfileId")):
            continue
        entry, titles = names(aid)
        if str(entry.get("type") or "").upper() == "MOVIE" and config.ANIME_RADARR_URL:
            # films go to Radarr; a short one ('Grendizer vs. Great Mazinger', 25 minutes) or one Radarr can't have is searched here
            if any(int(e.get("runtime") or 0) >= hunter.FILM_MIN_MINUTES or not e.get("runtime") for e in eps.values()) and (
                    dry or any(hunter.route_film(ser, e) for e in eps.values())):
                continue
        label = f"{ser.get('title')}: {titles[0] if titles else aid}"
        show_names = [ser.get("title")] + [a.get("title") for a in ser.get("alternateTitles") or [] if a.get("seasonNumber") in (None, -1)] + sibling_titles(aid, ser.get("tvdbId"))
        own = own_names(aid, titles, show_names, int(ser.get("year") or 0))
        plain = generic(own, show_names)
        ask = [t for t in titles if parser.norm_title(t) in own]
        head = heading([e.get("title") for e in eps.values()], ser.get("title"))
        if head:   # 'The Endless Odyssey: ...' thirteen times: 'Space Pirate Captain Harlock The Endless Odyssey'
            own.add(parser.norm_title(head))
            ask = ask[:1] + [head]
        if len(ask) > TITLES_PER_ENTRY:   # two different names, not two spellings of one
            more = [t for t in ask[1:] if parser.norm_title(t) in (entry.get("known") or ())] or ask[1:]
            far = min(more, key=lambda t: len(set(parser.norm_title(t).split()) & set(parser.norm_title(ask[0]).split())))
            ask = [ask[0], far]
        if not ask:
            if not dry:
                hunter._log(key, label, now, None, "no name of its own")
            out.append((ser.get("title"), aid, "no name of its own"))
            continue
        searched += 1
        res = {}
        try:
            for t in ask:
                for r in hunter._prowlarr_search(re.sub(r"\s+", " ", re.sub(r"[^\w\s'&-]", " ", t)).strip()):
                    res.setdefault(r.get("title") or "", r)
        except Exception as ex:
            report["errors"].append(f"{label}: {str(ex)[:80]}")
            continue
        used, failed = hunter._imported_titles(sid), hunter._Names()
        for e in eps.values():
            failed |= hunter._sent_and_failed(f"sonarr:ep:{e['id']}")
        failed = hunter._Names(failed)
        failed.families = hunter.raw_families()
        total = max([int(entry.get("episodes") or 0)] + list(eps))
        minutes = max([int(e.get("runtime") or 0) for e in eps.values()] + [int(entry.get("episode_minutes") or 0)]) or 24
        years = {int(str(e.get("airDate") or "0")[:4] or 0) for e in eps.values()} | {int(entry.get("year") or 0)}
        twins = twin_years(aid, titles) - {int(entry.get("year") or 0)}
        proved = proved_files()
        skip = lambda t: proved_other(t, aid, proved) or any(int(y) in twins for y in hunter._RE_YEAR.findall(t)) or t in failed or hunter._norm_rel(t) in used or any("crc:" + m.upper() in used for m in hunter._RE_CRC.findall(t))
        choose = lambda nums: pick(list(res.values()), own, total, nums, minutes, years - {0}, skip, plain)
        picks = choose(set(eps))
        done, why, open_, name_ok = {}, "", set(eps), True
        if picks and not dry:
            with any_version(ser):
                for _ in range(3):   # a copy Sonarr refuses is replaced by the next one
                    for r, nums in choose(open_) if open_ and name_ok else []:
                        failed.add(r["title"])
                        if sent >= PUSHES_PER_RUN:
                            break
                        ids, sps = [int(eps[n]["id"]) for n in nums], [int(eps[n]["episodeNumber"]) for n in nums]
                        name = next((x for x in (sent_name(r["title"], s, sps) for s in (re.sub(r"\s*\(\d{4}\)\s*$", "", ser["title"]), ser["title"]))
                                     if hunter._sonarr_maps_to(x, sid, ids)), None)
                        if not name:
                            why, name_ok = "Sonarr can't read the show's name", False
                            break
                        with db.db_conn() as c:   # noted before it is sent: the import needs it
                            _table(c)
                            c.execute("INSERT OR REPLACE INTO ova_grabs VALUES (?,?,?,?,?,?)",
                                      (parser.norm_title(name), aid, sid, json.dumps({n: int(eps[n]["id"]) for n in nums}), total, now))
                        ok, rej, _r = hunter._push("sonarr", dict(r, title=name), {"tvdbId": ser.get("tvdbId")})
                        if not ok:
                            why = why or "; ".join(rej)[:160]
                            continue
                        sent += 1
                        open_ -= set(nums)
                        done[r["title"]] = nums
                        for n in nums:
                            hunter._log(f"sonarr:ep:{eps[n]['id']}", f"{ser.get('title')} S00E{int(eps[n]['episodeNumber']):02d}", now,
                                        arrs.pushed_as(name, r["title"]), "found under its own name, any version")
        if not dry:
            hunter._log(key, label, now, None, f"{sum(map(len, done.values()))} special(s) found under their own name" if done else f"nothing usable among {len(res)} result(s)" + (f"; {why}" if why else ""), miss=not done)
            (report["sent"] if done else report["missed"]).append(f"{label}: {sum(map(len, done.values()))} special(s)")
        out.append((ser.get("title"), titles[0], done if not dry else {r["title"]: n for r, n in picks} or f"nothing among {len(res)}"))
    return out


def _number_in(name, own):
    """The one episode number in a file's name. -> int, 0 when it has none, None when it has several"""
    stem = _open_numbers(os.path.splitext(os.path.basename(name))[0])
    flat = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", stem).replace("_", " ")
    flat = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", flat)
    m = re.search(r"\bS\d{1,2}E(\d{1,3})\b", flat, re.I) or re.search(r"\b(?:ep(?:isode)?|ova|oad|vol(?:ume)?|night|act)\.? ?#?0*(\d{1,3})\b", flat, re.I) or re.search(r"(?<!\w)E(\d{2})(?!\w)", flat)
    if m:
        no = int(m.group(1))
    else:
        for n in sorted(own, key=len, reverse=True):   # digits in the title itself are no episode number
            if parser.norm_title(flat).startswith(n):
                flat = parser.norm_title(flat)[len(n):]
                break
        flat = re.sub(r"\b(?:x26[45]|h ?26[45]|\d{3,4}p|\d{3,4}x\d{3,4}|(?:8|10) ?bits?|(?:19|20)\d\d)\b", " ", flat, flags=re.I)
        nums = {int(x) for x in re.findall(r"(?<!\w)0*(\d{1,3})(?:v\d)?(?!\w)", flat)}
        if len(nums) != 1:
            return None if nums else _marked_number(stem)
        no = nums.pop()
    return no


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}


def _marked_number(stem):
    """'[Seto no Hanayome][OVA1 - Jin][BDRIP]' has its number in brackets, 'OVA II' in Roman figures. -> int, 0 when none"""
    m = re.search(r"\b(?:OVA|OAD|Vol|Episode|Ep)[ ._-]?0*(\d{1,2})(?!\d)", stem, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(?:OVA|OAD|Vol|Part|Episode)[ ._-]+(VIII|VII|VI|IV|IX|III|II|I|V|X)\b", re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", stem))
    if m:
        return _ROMAN[m.group(1).lower()]
    # 'New.Fist.of.the.North.Star.E02.The.Forbidden.Fist.DVD', 'Fate_Stay_Night_-_TV_Reproduction_II_[3xR-FLsnow]'
    m = re.search(r"(?<![A-Za-z0-9])E(\d{2})(?![A-Za-z0-9])", stem)
    if m:
        return int(m.group(1))
    m = re.search(r"[a-z]{3,}[ ._]+(VIII|VII|VI|IV|IX|III|II|I|V|X)\s*$", re.sub(r"[\s._]*(?:\[[^\]]*\]|\([^)]*\))", "", stem).strip(" ._"))
    return _ROMAN[m.group(1).lower()] if m else 0


# folders for a disc's extras, and Kenichi's shorts between two OVAs ('OVA 04 - 05 Special'), which Sonarr took for the fifth
_EXTRA_DIR = re.compile(r"/(?:extras?|bonus(?:es)?|specials?|sp|nc|creditless|menus?|scans)/", re.I)
_BETWEEN = re.compile(r"\b0*(\d{1,2})\s*-\s*0*(\d{1,2})\s+Special", re.I)


def _by_title(vids, titles):
    """Files without numbers, each naming one episode: 'Shiny Festa - Funky Note - Music is a Friend' and 'Shiny Festa Rhythmic
    Record: Music is a Friend'. -> {number: file}, only when every file and nothing twice"""
    words = lambda t: set(parser.norm_title(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", t or "")).split())
    eps = {n: words(t) for n, t in (titles or {}).items() if t}
    if len(eps) < 2 or len(vids) > len(eps):
        return {}
    common = set.intersection(*eps.values())
    got = {}
    for v in vids:
        f = words(os.path.splitext(os.path.basename(str(v["path"])))[0])
        score = sorted(((len((w - common) & f) / max(1, len(w - common)), n) for n, w in eps.items()), reverse=True)
        if score[0][0] < 0.5 or score[1][0] >= score[0][0] or score[0][1] in got:
            return {}
        got[score[0][1]] = v
    return got


def file_number(name, own, total):
    """The entry's episode a file is: by its name's own number; the only one of a one-episode entry. -> int or None"""
    no = _number_in(name, own)
    return 1 if no == 0 and total == 1 else no if no and no <= total else None


# what else a disc holds, numbered from 1 as well: 'Utawarerumono Special - Picture Drama 01'
_SIDE = re.compile(r"\b(?:picture drama|drama cd|audio drama|interview|commentary|nc ?(?:op|ed)|creditless|menu|preview|trailer|promo|making of)", re.I)


def plan(items, grab, own, titles=None):
    """-> [(file, Sonarr episode id)], or [] when the files can't be told apart.
    A number beyond the entry is never counted back from the season's length: 'Seitokai Yakuindomo Bleep - 14' and 'Drifters
    13 OVA' both turned out to be another OVA than the first one."""
    from . import hunter
    vids = [i for i in items if str(i.get("path") or "").lower().endswith(hunter._VIDEO) and int(i.get("size") or 0) > 8e6
            and not hunter._RE_EXTRA_FILE.search(os.path.splitext(os.path.basename(str(i["path"])))[0]) and not _SIDE.search(os.path.basename(str(i["path"])))]
    main = [i for i in vids if not _EXTRA_DIR.search(str(i["path"]).replace("\\", "/")) and not _BETWEEN.search(os.path.basename(str(i["path"])))]
    vids = main or vids
    if not vids:
        return []
    top = max(int(v["size"]) for v in vids)
    if grab["total"] == 1 and len(grab["episodes"]) == 1 and sum(int(v["size"]) > 0.3 * top for v in vids) == 1:
        return [(max(vids, key=lambda v: int(v["size"])), next(iter(grab["episodes"].values())))]
    total, raw = grab["total"], [_number_in(str(v["path"]), own) for v in vids]
    if len(vids) > 1 and not any(raw):
        return [(v, grab["episodes"][n]) for n, v in sorted(_by_title(vids, titles).items()) if n in grab["episodes"]]
    got = {}
    for v, no in zip(vids, raw):
        if no and no > total:
            continue   # another entry's episode in the same download ('Noragami OAD - 03' belongs to the second season's)
        n = no if no else 1 if no == 0 and total == 1 else None
        if n is None and int(v["size"]) < 0.3 * top:
            continue
        if n is None or n in got:
            return []
        got[n] = v
    return [(v, grab["episodes"][n]) for n, v in sorted(got.items()) if n in grab["episodes"]]


def import_grabs():
    """Finished downloads this module sent, file by file. -> downloads imported"""
    from . import hunter
    if not config.ANIME_SONARR_URL:
        return 0
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000&includeEpisode=true&includeUnknownSeriesItems=true", timeout=60) or {}
    done, seen = 0, set()
    for x in q.get("records") or []:
        dl = x.get("downloadId")
        if not dl or dl in seen or not (x.get("trackedDownloadState") == "importBlocked" or (x.get("trackedDownloadState") == "importPending" and x.get("statusMessages"))):
            continue
        g = grab_for(x.get("title"), dl)
        if not g:
            continue
        seen.add(dl)
        try:
            items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={g['series_id']}&filterExistingFiles=false", timeout=60) or []
        except Exception:
            continue
        ser = http_pool.arr_req("sonarr", "GET", f"/api/v3/series/{g['series_id']}", timeout=30) or {}
        own = {parser.norm_title(t) for t in names(g["anidb_id"])[1]} | {parser.norm_title(ser.get("title") or "")}
        named = {int(e["id"]): e.get("title") for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={g['series_id']}", timeout=60) or []}
        placed = plan(items, g, own, {n: named.get(int(i)) for n, i in g["episodes"].items()})
        if x.get("trackedDownloadState") == "importBlocked" and hunter._age_hours(x) >= 1 and not config.HUNT_DRY_RUN:
            filled = [e for e in g["episodes"].values() if hunter._ep_has_file(e)]
            if len(filled) == len(g["episodes"]):
                done += hunter._remove_queue(x, blocklist=False, why="its specials have their files already")
                continue
            if not placed:   # not left blocked for three days: another copy may be named better
                done += hunter._remove_queue(x, blocklist=True, why="its files can't be told apart, another copy is looked for")
                continue
        files = []
        for v, eid in placed:
            if hunter._ep_has_file(eid):
                continue
            q_ = next((c for c in (v.get("quality"), x.get("quality"), hunter._quality_by_size(f"{v.get('path')} {x.get('title')}")) if ((c or {}).get("quality") or {}).get("id")), None)
            if q_:
                files.append({"path": v["path"], "seriesId": g["series_id"], "episodeIds": [eid], "quality": q_, "languages": v.get("languages") or x.get("languages") or [],
                              "releaseGroup": v.get("releaseGroup") or "", "downloadId": dl, "indexerFlags": 0})
        if files:
            arrs.manual_import("sonarr", files)
            config.diag_log("IMPORT", f"Imported {len(files)} special(s) of '{x.get('title')}' by their number in AniDB entry {g['anidb_id']}")
            done += 1
    return done


def is_extra(dropped, kinds):
    """The file Sonarr imported by itself lay in the disc's extras folder and AniDB files it as no episode: the live show in
    'Bonus/RL/' of 'Azur Lane Queen's Orders' became both of its OVAs, because the folder's name was the only one Sonarr could
    read. kinds: AniDB's type of each episode the hash is linked to. -> bool"""
    return bool(kinds) and "episode" not in {str(k).lower() for k in kinds} and "normal" not in {str(k).lower() for k in kinds} \
        and bool(_EXTRA_DIR.search(str(dropped or "").replace("\\", "/")))


_CHECKED = set()


def drop_extras():
    """Downloads this module sent in the last three days that Sonarr imported by itself: extras in an OVA's place go. -> files removed"""
    from . import audit
    if not config.ANIME_SONARR_URL or config.HUNT_DRY_RUN or db.get_setting("guard_auto", "false").lower() != "true":
        return 0
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM ova_grabs WHERE at>?", (int(time.time()) - 3 * 86400,))]
    gone = 0
    for g in rows:
        ids = {int(i) for i in json.loads(g["episodes"]).values()}
        eps = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={g['series_id']}", timeout=60) or [] if int(e["id"]) in ids and e.get("hasFile")]
        new = {int(e["episodeFileId"]) for e in eps} - _CHECKED
        if not new:
            continue
        hist = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={g['series_id']}&eventType=downloadFolderImported", timeout=60) or []
        for fid in new:
            h = next((h for h in hist if str((h.get("data") or {}).get("fileId") or "") == str(fid)), None)
            dropped = ((h or {}).get("data") or {}).get("droppedPath")
            if not _EXTRA_DIR.search(str(dropped or "").replace("\\", "/")):
                _CHECKED.add(fid)
                continue
            path = (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=20) or {}).get("path") or ""
            f = (http_pool.shoko_req("GET", "/api/v3/File/PathEndsWith?include=XRefs&path=" + urllib.parse.quote(os.path.basename(path)), timeout=30) or [{}])[0]
            kinds = [((http_pool.shoko_req("GET", f"/api/v3/Episode/{e['ID']}?includeDataFrom=AniDB", timeout=20) or {}).get("AniDB") or {}).get("Type")
                     for s in f.get("SeriesIDs") or [] for e in s.get("EpisodeIDs") or [] if e.get("ID")]
            if not kinds:
                continue   # not linked yet: asked again
            _CHECKED.add(fid)
            if is_extra(dropped, kinds) and not audit.users_own_file("sonarr", fid):
                config.diag_log("GUARD", f"Extra in an OVA's place removed: {os.path.basename(path)} (came from {dropped})")
                audit.delete_arr_bad_file("sonarr", fid)
                gone += 1
    return gone
