"""Anitomy-inspired pure-Python anime filename parser & title/date helpers."""
import datetime
import os
import re

_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_GENERIC_EP = re.compile(r"^(episode|ep|ova|special|movie)\s*\d+$")
_RE_PAREN_YEAR = re.compile(r"\((\d{4})\)")
_RE_RANGE_CODE = re.compile(r"^[SCTOP]?\d+$", re.I)
_RE_RANGE_NORMAL = re.compile(r"^(?:movie|ep|episode|part|normal)\s*#?\s*(\d+)$", re.I)
_RE_RANGE_SP = re.compile(r"^(?:special|sp)\s*#?\s*(\d+)$", re.I)
_RE_RANGE_OVA = re.compile(r"^(?:ova|o)\s*#?\s*(\d+)$", re.I)
_RE_SE = re.compile(r"S(\d{1,2})E(\d{1,4})(?:v(\d))?", re.I)
_RE_SE_ALT = re.compile(r"(?:^|[\s._-])(?:S(\d{1,2})[\s._-]+[-–]?[\s._-]*|(\d{1,2})x)(\d{1,4})(?:v(\d))?(?:[\s._\-\[\(]|$)", re.I)
_RE_SE_ABS = re.compile(r"S\d{1,2}E\d{1,4}\s+[-–]\s+(\d{1,4})\b", re.I)
_RE_EP_WORD = re.compile(r"(?:^|[\s._-])(?:ep(?:isode)?\.?|#)\s*(\d{1,4})(?:v(\d))?(?:[\s._\-\[\(]|$)", re.I)
_RE_DASH_EP = re.compile(r"[\s._]+[-–][\s._]+(\d{1,4})(?:\.5)?(?:v(\d))?(?:[\s._\-\[\(]|$)", re.I)
_RE_EP_RANGE = re.compile(r"S(\d{1,2})E(\d{1,4})\s*[-–]\s*E?(\d{1,4})|(?:^|[\s._\-\(\[])(\d{1,3})\s*[-–~]\s*(\d{1,3})(?:[\s._\-\)\]]|$)", re.I)
_RE_SEASON_DASH = re.compile(r"(?<=[a-z!?][ ._])([2-9])-(0\d)(?:v(\d))?(?=[\s._\[(]|$)", re.I)   # 'Birdy.Decode.2-01': season 2, episode 1, never a range
_RE_NOISE_NUM = re.compile(r"\b(19|20)\d{2}\b|1080p|720p|480p|2160p|4k|x264|x265|h\.?264|h\.?265|hevc|av1|(?:8|10|12)[ ._-]?bits?|ac3|eac3|aac|flac|opus|dts|truehd|(?<!\d)(?:5\.1|2\.0|7\.1)(?!\d)|\b\d{3,4}x\d{3,4}\b", re.I)
_RE_BARE_EP = re.compile(r"(?:^|[\s._-])(\d{1,4})(?:v\d)?(?:[\s._\-\[\(]|$)")
_RE_EP_TITLE = re.compile(r"S\d{1,2}E\d{1,4}(?:\s+[-–]\s+\d{1,4})?\s*[-–]\s*([^\[\(]+)", re.I)
_RE_SEASON_DIR = re.compile(r"^(season|s)\s*\d+$|^(specials|ovas?|extras?)$", re.I)
_RE_BRACKETS = re.compile(r"\[[^\]]*\]|\([^\)]*\)")
_RE_RELEASE_TAIL = re.compile(r"\b(S\d{1,2}E\d{1,4}|E\d{2,4}|Season\s*\d+|1080p|720p|2160p|WEB-?DL|BluRay|BDRip|x264|x265|HEVC|Dual.?Audio)\b.*", re.I)
_RE_PATH_IDS = [
    (re.compile(r"\[(?:tvdb|tvdbid)[-_](\d+)\]", re.I), "tvdb_id", int),
    (re.compile(r"\[(?:tmdb|tmdbid)[-_](\d+)\]", re.I), "tmdb_id", int),
    (re.compile(r"\[(?:imdb|imdbid)[-_](tt\d+)\]", re.I), "imdb_id", str.lower),
    (re.compile(r"\[(?:anidb|anidbid)[-_](\d+)\]", re.I), "anidb_id", int),
]
_RE_SOURCE_JUNK = re.compile(r"\b(NCOP\d*|NCED\d*|Creditless|Textless|Trailer|Teaser|PV\d*|CM\d*|Menu|Bonus|Featurette|Interview|Recap|Preview)\b", re.I)
_RE_SOURCE_OVA = re.compile(r"\b(OVA|OAD|SP\d+)\b", re.I)
_RE_SRC_YEAR = re.compile(r"(?:^|[\s._\-\(\[])((?:19|20)\d{2})(?:$|[\s._\-\)\]])")
_RE_CRC_HASH = re.compile(r"\[([0-9A-Fa-f]{8})\]")
_RE_MULTI_EP = re.compile(r"S\d{1,2}E\d{1,4}\s*[-–]\s*E?\d{1,4}|(?:^|[\s._\-\(\[])\d{1,3}\s*[-–~]\s*\d{1,3}(?:[\s._\-\)\]]|$)|\b(batch|complete|season\s*\d+\s*pack)\b", re.I)
_RE_BLURAY = re.compile(r"\b(blu-?ray|bdrip|bdremux|remux|bdmv)\b", re.I)
_RE_DUAL_AUDIO = re.compile(r"\b(dual[\s._-]?audio|multi[\s._-]?audio)\b|[\[\(](?:JA\+EN|EN\+JA|JPN\+ENG|ENG\+JPN)[\]\)]", re.I)
_RE_GROUP_LEAD = re.compile(r"^\[([^\]]{1,40})\]")
_RE_GROUP_TAIL = re.compile(r"-([A-Za-z0-9_]{2,24})$")
_RE_RES = re.compile(r"\b(2160p|1080p|720p|480p|4K)\b", re.I)
_STOP_WORDS = {"the", "a", "an", "of", "to", "in", "on", "at", "for", "and", "or", "is", "are", "part", "ep"}


def bracket_group(t):
    """A group an indexer wrote without its brackets: 'AsukaRaws Seihantai na Kimi to Boku - 24' -> '[AsukaRaws] Seihantai ...'.
    Read as part of the title, no list knew the show, and it was taken for 'Kimi to Boku'. -> name"""
    return re.sub(r"^\s*([A-Za-z0-9]*[a-z0-9]-?(?:Raws|Subs|Fansubs?))[ ._-]+(?=[A-Za-z])", r"[\1] ", str(t or ""))


def norm_title(s):
    return _RE_NON_ALNUM.sub(" ", (s or "").lower()).strip()


def titles_agree(t1, t2):
    n1, n2 = norm_title(t1), norm_title(t2)
    if not n1 or not n2 or n1 in ("tba", "tbd", "to be announced") or n2 in ("tba", "tbd", "to be announced"):
        return True
    if _RE_GENERIC_EP.match(n1) or _RE_GENERIC_EP.match(n2):
        return True
    if n1 == n2 or n1 in n2 or n2 in n1:
        return True
    w1 = {w for w in n1.split() if len(w) >= 2 and w not in _STOP_WORDS}
    w2 = {w for w in n2.split() if len(w) >= 2 and w not in _STOP_WORDS}
    if not w1 or not w2:
        return True
    return bool(w1 & w2)


def titles_genuinely_match(t1, t2):
    n1, n2 = norm_title(t1), norm_title(t2)
    if not n1 or not n2:
        return False
    generic = ("tba", "tbd", "to be announced")
    if n1 in generic or n2 in generic or _RE_GENERIC_EP.match(n1) or _RE_GENERIC_EP.match(n2):
        return False
    if n1 == n2 or (min(len(n1), len(n2)) >= 6 and (n1 in n2 or n2 in n1)):
        return True
    extra_stop = _STOP_WORDS | {"night", "chapter", "story", "episode", "act"}
    w1 = {w for w in n1.split() if len(w) >= 3 and w not in extra_stop}
    w2 = {w for w in n2.split() if len(w) >= 3 and w not in extra_stop}
    if not w1 or not w2:
        return False
    return (len(w1 & w2) / min(len(w1), len(w2))) >= 0.4


def parse_date(d):
    if not d or len(d) < 10:
        return None
    try:
        return datetime.date.fromisoformat(d[:10])
    except ValueError:
        return None


def parse_iso_ts(s):
    if not s:
        return None
    try:
        return int(datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def title_year_conflicts(title, target_dt):
    if not title or not target_dt:
        return False
    m = _RE_PAREN_YEAR.search(title)
    return bool(m and abs(int(m.group(1)) - target_dt.year) > 1)


def extract_source_year(text):
    if not text:
        return None
    cleaned = _RE_CRC_HASH.sub(" ", str(text))
    cleaned = re.sub(r"\b(1080p|2160p|720p|480p|x264|x265|h264|h265)\b", " ", cleaned, flags=re.I)
    years = [int(y) for y in _RE_SRC_YEAR.findall(cleaned) if 1960 <= int(y) <= 2035]
    return years[-1] if years else None


def normalize_range_val(val):
    s = str(val or "").strip()
    if not s:
        return ""
    if _RE_RANGE_CODE.match(s):
        return s.upper()
    m = _RE_RANGE_NORMAL.match(s)
    if m:
        return m.group(1)
    m = _RE_RANGE_SP.match(s)
    if m:
        return f"S{m.group(1)}"
    m = _RE_RANGE_OVA.match(s)
    if m:
        return f"O{m.group(1)}"
    return ""


def extract_path_ids(rel_path):
    ids = {}
    for pat, key, conv in _RE_PATH_IDS:
        m = pat.search(rel_path or "")
        if m:
            ids[key] = conv(m.group(1))
    return ids


def basename(name):
    """The file part of a path. A '/' inside (...) or [...] is part of the name ('(Japanese, Italian/Deutsch Dubs)'),
    not a folder separator."""
    s = re.sub(r"[(\[][^)\]]*[)\]]", lambda m: m.group(0).replace("/", " "), (name or "").replace("\\", "/"))
    return os.path.basename(s)


def parse_anime_filename(filename):
    """Anitomy-style pure-Python tokenizer: safely parses numeric titles (86, Mob Psycho 100), S3_-_07, 2x11, 12.5, v2, etc."""
    base = basename(filename)
    root, ext = os.path.splitext(base)
    if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext or ""):
        base = root   # a real extension; release names ("[grp.] Show S1-5 ...") have dots that aren't one
    crc_m = _RE_CRC_HASH.search(base)
    res_m = _RE_RES.search(base)
    grp_m = _RE_GROUP_LEAD.search(base) or _RE_GROUP_TAIL.search(base)

    # Strip bracketed/parenthesized tech tags before extracting episode numbers so [1080p] / [FD7BE247] never confuse parser
    stripped = _RE_BRACKETS.sub(" ", base)
    if " " not in stripped.strip() and stripped.count("_") >= 2:
        stripped = stripped.replace("_", " ")   # '[WHW]_Bubblegum_Crisis_Tokyo_2040_15_[DVD...]' was read as episode 2040
    stripped = re.sub(r"\s+", " ", stripped).strip()

    season, ep, abs_ep, ep_end, ver = None, None, None, None, None
    title_cut = stripped

    m_se = _RE_SE.search(stripped)
    if m_se:
        season, ep = int(m_se.group(1)), int(m_se.group(2))
        ver = int(m_se.group(3)) if m_se.group(3) else None
        title_cut = stripped[:m_se.start()]
        m_abs = _RE_SE_ABS.search(stripped)
        if m_abs and int(m_abs.group(1)) >= ep:
            abs_ep = int(m_abs.group(1))
    else:
        m_alt = _RE_SE_ALT.search(stripped)
        m_part = re.search(r"\b(?:part|cour)[ ._][2-9]-0\d", stripped, re.I)
        m_sd = None if m_alt or re.search(r"(?:\b(?:ep|eps|episodes?|vol|volumes?)|_ep)[ ._]*[2-9]-0\d", stripped, re.I) else _RE_SEASON_DASH.search(stripped)
        if m_alt:
            season = int(m_alt.group(1) or m_alt.group(2))
            ep = int(m_alt.group(3))
            ver = int(m_alt.group(4)) if m_alt.group(4) else None
            title_cut = stripped[:m_alt.start()]
        elif m_sd:
            season, ep = int(m_sd.group(1)), int(m_sd.group(2))
            if m_part:   # 'Diamond.no.Ace-Act.II.Second.Season.Part.2-07' is episode 7
                season = None
            ver = int(m_sd.group(3)) if m_sd.group(3) else None
            title_cut = stripped[:m_sd.end(1) if m_part else m_sd.start()]
        else:
            m_epw = _RE_EP_WORD.search(stripped)
            if m_epw:
                ep = int(m_epw.group(1))
                ver = int(m_epw.group(2)) if m_epw.group(2) else None
                title_cut = stripped[:m_epw.start()]
            else:
                # Dash-separated episode number (rightmost match protects numeric titles like "86 - 05" & "Mob Psycho 100 - 03")
                cleaned = _RE_NOISE_NUM.sub(" ", stripped)
                dash_matches = list(_RE_DASH_EP.finditer(cleaned))
                if dash_matches:
                    md = dash_matches[-1]
                    ep = int(md.group(1))
                    ver = int(md.group(2)) if md.group(2) else None
                    title_cut = cleaned[:md.start()]
                else:
                    # Fallback: rightmost bare number that isn't at index 0 (avoids "86" or "300" title)
                    bare = [m for m in _RE_BARE_EP.finditer(cleaned) if m.start() > 0]
                    if bare:
                        # 'Uchuu Senkan Yamato 2202 Season 1 (BD 720p)' is a season, not its first episode: it replaced
                        # Star Blazers (1974) S01E01
                        whole = re.search(r"[\s._-]*\bseason[\s._]*$", cleaned[:bare[-1].start(1)], re.I)
                        if whole:
                            season = int(bare[-1].group(1))
                        else:
                            ep = int(bare[-1].group(1))
                        title_cut = cleaned[:whole.start() if whole else bare[-1].start()]

    m_rng = _RE_EP_RANGE.search(stripped)
    if m_rng:
        e2 = int(m_rng.group(3) or m_rng.group(5))
        if ep is not None and e2 > ep and (e2 - ep) <= 50:
            ep_end = e2

    title = re.sub(r"[._]+", " ", title_cut)
    title = _RE_RELEASE_TAIL.sub(" ", title)
    title = re.sub(r"\s+", " ", title).strip(" -_")[:80]

    return {
        "group": grp_m.group(1) if grp_m else None,
        "title": title,
        "season": season,
        "episode": ep,
        "absolute": abs_ep,
        "ep_end": ep_end,
        "version": ver,
        "resolution": res_m.group(1) if res_m else None,
        "dual_audio": bool(_RE_DUAL_AUDIO.search(base)),
        "is_bluray": bool(_RE_BLURAY.search(base)),
        "is_junk": bool(_RE_SOURCE_JUNK.search(base)),
        "is_ova": bool(_RE_SOURCE_OVA.search(base)),
        "crc32": crc_m.group(1).upper() if crc_m else None,
    }


def extract_ep_hint(filename):
    p = parse_anime_filename(filename)
    return p["season"], p["episode"], p["absolute"]


def extract_filename_ep_title(filename):
    base = os.path.splitext(filename or "")[0]
    m = _RE_EP_TITLE.search(base)
    if m:
        t = re.sub(r"\.{2,}$", "", re.sub(r"\s+", " ", m.group(1))).strip(" -._")
        if len(t) >= 3:
            return t[:80]
    return ""


def get_parent_folder(rel_path):
    parts = [p for p in (rel_path or "").replace("\\", "/").split("/") if p]
    if len(parts) >= 2:
        cand = parts[-2]
        if _RE_SEASON_DIR.match(cand) and len(parts) >= 3:
            return parts[-3]
        return cand
    return ""


def clean_query(path_str):
    parts = [p for p in (path_str or "").replace("\\", "/").split("/") if p]
    folder = get_parent_folder(path_str or "")
    fname = os.path.splitext(parts[-1])[0] if parts else (path_str or "")
    base = folder or fname
    base = _RE_BRACKETS.sub(" ", base)
    base = _RE_RELEASE_TAIL.sub(" ", base)
    base = re.sub(r"[._]+", " ", base)
    return re.sub(r"\s+", " ", base).strip(" -")[:80]
