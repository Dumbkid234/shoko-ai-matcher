"""Deterministic evidence for Arr Guard decisions.

Before v8.7 the AI picked the action and also wrote the explanation, and the explanation was
sometimes invented (Re:ZERO "2018 episode", xxxHOLiC "DVD is higher quality"). Here every
decision is backed by checks the app can run itself:

  1. Runtime     - real file length (Shoko MediaInfo) vs the Shoko episode it is linked to
                   and vs what the Sonarr/Radarr slot expects.
  2. Release     - the original release name from Sonarr/Radarr history (SxxEyy or "- 13").
  3. Target slot - where the file really belongs: already holding that episode, empty, or
                   holding something else.

`gather()` collects the facts for one audit row, `signals()` turns them into independent
"this file is wrong here" signals, and `decide()` applies fixed rules. Destructive actions
need at least two independent signals (see `delete_allowed()`).
"""
import datetime
import os
import re
import urllib.parse

from . import clients, db, http_pool, parser

_RE_SLOT = re.compile(r"^S(\d{1,2})E(\d{1,4})", re.I)
_RE_BELONGS = re.compile(r"Actually belongs in Sonarr S(\d{1,2})E(\d{1,4})", re.I)
_RE_VALID_COPY = re.compile(r"Valid copy already exists at S(\d{1,2})E(\d{1,4})", re.I)
_RE_SHOKO_EP = re.compile(r"\|\s*(Episode|Special|Credits|Trailer|Parody|Other)\s+(\d+)\s*-", re.I)
_RE_PREIMPORT = re.compile(r"Pre-import:\s*(.+)$", re.I)
_RE_REL_SE = re.compile(r"S(\d{1,2})E(\d{1,4})", re.I)
_RE_REL_ABS = re.compile(r"(?:^|[\s_\]])-\s*(\d{1,4})(?:v\d)?(?=[\s_\[(.]|$)")
_DATE_ONLY_PREFIXES = ("Shoko ED2K aired", "Shoko ED2K (")
_QUALITY_SRC = (("remux", 7), ("bluray", 6), ("bdrip", 6), ("webdl", 5), ("web-dl", 5), ("webrip", 5), ("hdtv", 4), ("dvd", 3), ("sdtv", 2))


def _mismatch(a, b, rel=0.4, abs_min=6.0):
    """True when two runtimes (minutes) clearly describe different content."""
    if not a or not b:
        return False
    return abs(a - b) >= abs_min and abs(a - b) / max(a, b) >= rel


_RE_LANG_TAG = re.compile(r"\[((?:[A-Z]{2,3})(?:\+[A-Z]{2,3})*)\]")
_ORIGINAL = {"JA", "JP", "JPN", "ZH", "CHI", "ZHO", "KO", "KOR"}
_ENGLISH = {"EN", "ENG"}


def audio_langs(name):
    """Audio languages from Sonarr/Radarr-renamed files ('[JA+EN]', '[ZH]') or release words."""
    tags = set()
    for m in _RE_LANG_TAG.finditer(name or ""):
        tags.update(m.group(1).split("+"))
    n = (name or "").lower()
    if not tags:
        if re.search(r"dual[ ._-]?audio|\bdual\b|\bmulti\b", n):
            tags.update({"JA", "EN"})
        elif re.search(r"\b(eng(lish)?[ ._-]?dub|dubbed)\b", n):
            tags.add("EN")
    return tags


def origin_of(names):
    """'zh'/'ko' when any copy carries a Chinese/Korean track (donghua / Korean animation), else 'ja'."""
    tags = set().union(*(audio_langs(n) for n in names)) if names else set()
    if tags & {"ZH", "CHI", "ZHO"}:
        return "zh"
    if tags & {"KO", "KOR"}:
        return "ko"
    return "ja"


def audio_rank(name, origin="ja"):
    """Your profile's order: original + English (3) > original only (2) > unknown (1) > dub without the original (0).
    For donghua (origin zh/ko) a Japanese-only track is a dub."""
    tags = audio_langs(name)
    if not tags:
        return 1
    orig_codes = {"ja": {"JA", "JP", "JPN"}, "zh": {"ZH", "CHI", "ZHO"}, "ko": {"KO", "KOR"}}.get(origin, _ORIGINAL)
    has_orig = bool(tags & orig_codes) or (origin == "zh" and bool(tags & {"JA"}) and bool(tags & {"ZH"}))
    has_en = bool(tags & _ENGLISH)
    if has_orig and has_en:
        return 3
    if has_orig:
        return 2
    return 0


def audio_rank_tracks(langs, origin="ja"):
    """audio_rank from the file's real audio tracks (Shoko MediaInfo language codes), or None when unknown. Names
    guess: a release folder named '[hchcsen] ... [BD Remux 1080p AVC FLAC]' says nothing about its Japanese track."""
    codes = {str(x or "").strip().lower() for x in langs or []} - {"", "und", "unknown", "mis", "zxx"}
    if not codes:
        return None
    orig = {"ja": {"ja", "jpn", "jp"}, "zh": {"zh", "chi", "zho", "cmn", "yue"}, "ko": {"ko", "kor"}}.get(origin, {"ja", "jpn"})
    has_orig, has_en = bool(codes & orig), bool(codes & {"en", "eng"})
    return 3 if (has_orig and has_en) else (2 if has_orig else 0)


def quality_rank(name):
    """(resolution, source) from a filename's quality tags, e.g. [Bluray-576p] -> (576, 6). Audio is ranked separately
    and first: a dual-audio WEB-DL beats a sub-only Bluray."""
    n = (name or "").lower()
    m = re.search(r"(2160|1080|720|576|480)p", n)
    res = int(m.group(1)) if m else (480 if "sdtv" in n or "dvd" in n else 0)
    src = next((v for k, v in _QUALITY_SRC if k in n), 0)
    return res, src


def _shoko_file(fid):
    try:
        return http_pool.shoko_req("GET", f"/api/v3/File/{int(fid)}?include=XRefs", timeout=10) or {}
    except Exception:
        return {}


def _linked_episode(fobj, cache):
    """(series_id, episode dict) of the first Shoko episode this file is linked to."""
    for blk in (fobj.get("SeriesIDs") or []):
        sid = (blk.get("SeriesID") or {}).get("ID")
        # a file's own (100%) link first: a partial link only says it is also part of a compilation movie
        eps = sorted(blk.get("EpisodeIDs") or [], key=lambda e: -int(((e.get("Percentage") or {}).get("Size") if isinstance(e.get("Percentage"), dict) else 100) or 100))
        for ep in eps:
            eid = ep.get("ID")
            if sid and eid:
                for e in clients.shoko_list_episodes(int(sid), cache=cache):
                    if int(e["episode_id"]) == int(eid):
                        return int(sid), e
    return None, None


def _link_source(fid):
    """'manual' when this app linked the file (hash unknown to AniDB), else 'anidb_hash'."""
    try:
        with db.db_conn() as c:
            r = c.execute("SELECT status FROM proposals WHERE file_id=?", (int(fid),)).fetchone()
        return "manual" if r and r["status"] == "approved" else "anidb_hash"
    except Exception:
        return "anidb_hash"


def _release(row):
    m = _RE_PREIMPORT.search(row.get("actual_label") or "")
    name = (m.group(1).strip() if m else "")[:160]
    bn = os.path.basename(name.replace("\\", "/")) or name
    se = _RE_REL_SE.search(bn)
    if se:
        return {"name": bn, "season": int(se.group(1)), "episode": int(se.group(2)), "absolute_numbered": False}
    ab = _RE_REL_ABS.search(bn)
    return {"name": bn, "season": None, "episode": int(ab.group(1)) if ab else None, "absolute_numbered": bool(ab)}


def _sonarr_slot_state(series_title, season, episode, shoko_eid, cache):
    """'same_episode' | 'other_file' | 'empty' | 'unknown' for a Sonarr slot."""
    s = next((x for x in clients.sonarr_series_list() if x.get("title") == series_title), None)
    if not s:
        return "unknown"
    eps = cache.get_or_set(("ev_eps", int(s["id"])), lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=20) or [])
    ep = next((e for e in eps if int(e.get("seasonNumber") or 0) == season and int(e.get("episodeNumber") or 0) == episode), None)
    if not ep:
        return "unknown"
    if not ep.get("hasFile") or not ep.get("episodeFileId"):
        return "empty"
    try:
        ef = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(ep['episodeFileId'])}", timeout=15) or {}
        bn = os.path.basename(str(ef.get("relativePath") or ef.get("path") or "").replace("\\", "/"))
        cache.get_or_set(("ev_occupant", series_title, season, episode), lambda: {"ef_id": int(ef.get("id") or 0), "name": bn, "size": int(ef.get("size") or 0)})
        data = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(bn, safe='')}", timeout=10)
        items = data.get("List", []) if isinstance(data, dict) else (data or [])
        if not items:
            return "unknown_file"   # a file Shoko has no record of: nothing proves what it is
        if items and shoko_eid:
            other = _shoko_file(items[0]["ID"])
            eids = {int(e.get("ID")) for b in (other.get("SeriesIDs") or []) for e in (b.get("EpisodeIDs") or []) if e.get("ID")}
            return "same_episode" if int(shoko_eid) in eids else "other_file"
    except Exception:
        pass
    return "other_file"


def gather(row, cache=None):
    """Facts for one audit row. Every field may be None when the data isn't available."""
    cache = cache or clients.ScanCache()
    ev = {"audit_key": row.get("audit_key"), "slot": None, "file_min": None, "shoko_ep_min": None, "slot_min": None,
          "slot_min_reliable": False, "link_source": None, "shoko_ep_type": None, "shoko_ep_number": None,
          "release": _release(row), "target_slot": None, "target_state": None, "repeat": False, "s00_count": None}
    m = _RE_SLOT.match((row.get("target_label") or "").strip())
    if m:
        ev["slot"] = (int(m.group(1)), int(m.group(2)))
    m = _RE_SHOKO_EP.search(row.get("actual_label") or "")
    if m:
        ev["shoko_ep_type"], ev["shoko_ep_number"] = m.group(1).title(), int(m.group(2))

    fid, shoko_eid = row.get("shoko_file_id"), None
    if fid:
        fobj = _shoko_file(fid)
        mi = clients.shoko_mediainfo(int(fid), cache=cache) or {}
        ev["file_min"] = mi.get("duration_min") or clients._parse_dur_min(fobj.get("Duration"))
        ev["link_source"] = _link_source(fid)
        _, ep = _linked_episode(fobj, cache)
        if ep:
            shoko_eid = ep["episode_id"]
            ev["shoko_ep_min"] = ep.get("duration_min")
            ev["shoko_ep_type"] = ev["shoko_ep_type"] or ep.get("type")
            ev["shoko_ep_number"] = ev["shoko_ep_number"] or ep.get("number")

    try:
        if row.get("arr_type") == "radarr":
            mv = next((x for x in clients.radarr_movie_list() if x.get("title") == row.get("title")), None)
            if mv and mv.get("runtime"):
                ev["slot_min"], ev["slot_min_reliable"] = float(mv["runtime"]), True
        else:
            s = next((x for x in clients.sonarr_series_list() if x.get("title") == row.get("title")), None)
            ep_rt = None
            if s and ev["slot"]:
                eps = cache.get_or_set(("ev_eps", int(s["id"])), lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=20) or [])
                ep = next((e for e in eps if (int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)) == ev["slot"]), None)
                ep_rt = (ep or {}).get("runtime")   # Sonarr v4: per-episode runtime from TVDB, 0 when unknown
                if ev["slot"][0] == 0:
                    ev["s00_count"] = sum(1 for e in eps if int(e.get("seasonNumber") or 0) == 0)
            if ep_rt:
                ev["slot_min"], ev["slot_min_reliable"] = float(ep_rt), True
            elif s and s.get("runtime"):
                # Shown for context only: the series average says nothing about a season of movies
                # (Tamayura) or a special/music video, so it never counts as a signal
                ev["slot_min"], ev["slot_min_reliable"] = float(s["runtime"]), False
    except Exception:
        pass

    rsn = row.get("reason") or ""
    vc, bl = _RE_VALID_COPY.search(rsn), _RE_BELONGS.search(rsn)
    if vc:
        ev["target_slot"], ev["target_state"] = f"S{int(vc.group(1)):02d}E{int(vc.group(2)):02d}", "same_episode"
    elif bl and row.get("arr_type") == "sonarr":
        ts, te = int(bl.group(1)), int(bl.group(2))
        ev["target_slot"] = f"S{ts:02d}E{te:02d}"
        try:
            ev["target_state"] = _sonarr_slot_state(row.get("title"), ts, te, shoko_eid, cache)
            occ = cache.get_or_set(("ev_occupant", row.get("title"), ts, te), lambda: None)
            if occ:
                ev["target_file"] = occ
            if row.get("arr_file_id"):
                me = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{int(row['arr_file_id'])}", timeout=15) or {}
                ev["file_name"] = os.path.basename(str(me.get("relativePath") or "").replace("\\", "/"))
                ev["file_size"] = int(me.get("size") or 0)
        except Exception:
            ev["target_state"] = "unknown"
    return ev


def signals(ev, row):
    """Independent reasons to believe the file does NOT belong in its slot, plus warnings."""
    wrong, warn = [], []
    if ev.get("link_source") == "anidb_hash":
        wrong.append("hash: AniDB identifies the file by its hash as a different episode")
    elif ev.get("link_source") == "manual":
        warn.append("Shoko's link was made by this app, not by AniDB's hash, so it is only as good as that match")
    # Different show by its own metadata: the audit found the hash's series is not the Sonarr show (TVDB-folded sequels
    # are already excluded there) AND the two air dates are years apart. Saint Seiya: the 2024 CGI remake's
    # "Demon Roses" was released under a 1986 S03E07 name; the runtime fits, so the hash alone wasn't enough.
    rsn = row.get("reason") or ""
    if ", NOT Sonarr show" in rsn:
        yrs = [int(y) for y in re.findall(r"aired (\d{4})-\d{2}-\d{2}", rsn)] + [int(y) for y in re.findall(r"filed it under (\d{4})-\d{2}-\d{2}", rsn)]
        if len(yrs) >= 2 and abs(yrs[0] - yrs[1]) >= 3:
            wrong.append(f"show: the hash belongs to a different show that aired in {yrs[0]}, not this {yrs[1]} episode")
    fm, sm = ev.get("file_min"), ev.get("slot_min")
    if fm and sm and ev.get("slot_min_reliable") and _mismatch(fm, sm):
        wrong.append(f"runtime: file is {fm:.0f} min, the slot expects about {sm:.0f} min")
    if ev.get("target_state") == "same_episode":
        wrong.append(f"duplicate: {ev.get('target_slot')} already holds this episode")
    rel, slot = ev.get("release") or {}, ev.get("slot")
    if rel.get("episode") is not None and slot and ev.get("shoko_ep_number") is not None:
        if rel["episode"] == ev["shoko_ep_number"] and rel["episode"] != slot[1] and not rel.get("absolute_numbered"):
            wrong.append(f"release: the release itself is labelled episode {rel['episode']}, not E{slot[1]:02d}")
    if ev.get("repeat"):
        # Not counted as a signal: if the first delete was a mistake, the "repeat" would only echo it
        warn.append("repeat: this slot was already deleted once and the same file came back; a correct file re-downloading looks exactly like this")
    st, at = _shoko_ep_title(row), _slot_title(row)
    rel_txt = re.sub(r"[._\[\]()]+", " ", (rel or {}).get("name") or "")
    if meaningful_title(st) and rel_txt and parser.titles_genuinely_match(st, rel_txt) and at and not parser.titles_genuinely_match(at, rel_txt):
        wrong.append(f"release: the release name matches '{st[:40]}', not '{at[:40]}'")
    if meaningful_title(st) and at and parser.titles_genuinely_match(st, at):
        warn.append(f"agrees: Shoko's episode title '{st[:50]}' matches the slot '{at[:50]}', so the file is probably right")
    if fm and ev.get("shoko_ep_min") and _mismatch(fm, ev["shoko_ep_min"]):
        warn.append(f"link_suspect: file is {fm:.0f} min but the Shoko episode it is linked to is {ev['shoko_ep_min']:.0f} min")
    # a release that names its season in words ('Regenesis 2nd Season - 09') numbers episodes within that season:
    # not absolute numbering, so searching again won't grab the same file once the season rule blocks it
    season_worded = bool(re.search(r"(?i)\b\d{1,2}(?:st|nd|rd|th)\s+season\b|\bseason\s+\d{1,2}\b", (rel or {}).get("name") or ""))
    if rel.get("absolute_numbered") and not season_worded and rel.get("episode") is not None and rel["episode"] == ev.get("shoko_ep_number") and slot and rel["episode"] != slot[1]:
        warn.append(f"numbering: '{rel['name'][:60]}' uses absolute/AniDB numbering ({rel['episode']}); Sonarr maps that number to {row.get('target_label', '')[:6]}, so searching again grabs the same file")
    return wrong, warn


_RE_SHOKO_TITLE = re.compile(r"\|\s*(?:Episode|Special|Credits|Trailer|Parody|Other)\s+\d+\s*-\s*(.*?)\s*\[", re.I)


_GENERIC_TITLES = re.compile(r"^(ova|oad|ona|special|specials|movie|the movie|complete movie|tv special|recap|summary|opening|ending|"
                             r"music video|pv|cm|trailer|preview|extra|bonus|web|part \d+|vol(ume)? \d+|episode \w+|ep \d+|tba|tbd|\d+)$", re.I)


def meaningful_title(t):
    """A title specific enough to identify content: not 'OVA', 'Movie', 'Episode 5', 'TBA'..."""
    n = parser.norm_title(t or "")
    return len(n) >= 6 and not _GENERIC_TITLES.match(n)


def _shoko_ep_title(row):
    m = _RE_SHOKO_TITLE.search(row.get("actual_label") or "")
    return m.group(1).strip() if m else ""


def _slot_title(row):
    tl = (row.get("target_label") or "").strip()
    if row.get("arr_type") == "radarr":
        return re.sub(r"\s*\(\d{4}\)\s*$", "", tl.split(" — ")[0]).strip()
    m = re.match(r"^S\d+E\d+(?:\s*\(abs [^)]*\))?\s*-\s*(.*?)\s*(?:\[[^\]]*\])?$", tl)
    return m.group(1).strip() if m else ""


def delete_allowed(wrong):
    return len(wrong) >= 2


def is_date_only(row, ev):
    """Only the air date disagrees: same episode number (or the show's only special), no move suggested."""
    rsn = row.get("reason") or ""
    if not rsn.startswith(_DATE_ONLY_PREFIXES) or "Actually belongs" in rsn or "Wrong Duplicate" in rsn or "NOT " in rsn:
        return False
    slot, num = ev.get("slot"), ev.get("shoko_ep_number")
    if not slot or num is None or num != slot[1]:
        return False
    fm, sm, reliable = ev.get("file_min"), ev.get("slot_min"), ev.get("slot_min_reliable")
    if fm and sm and reliable and _mismatch(fm, sm):
        return False
    if slot[0] == 0:
        # "Special 1" vs S00E01 only means something when there is one special, or the runtime confirms it;
        # OVA release dates can be years apart (Masamune-kun: 495 days), so no date limit here
        return ev.get("s00_count") == 1 or bool(fm and sm and reliable)
    dates = re.findall(r"(\d{4}-\d{2}-\d{2})", rsn)
    if len(dates) >= 2:
        d1, d2 = datetime.date.fromisoformat(dates[0]), datetime.date.fromisoformat(dates[1])
        if abs((d1 - d2).days) > 120:   # months apart in a regular season: more likely a different episode
            return False
    return True


def decide(rows_ev):
    """Fixed rules over [(row, ev, wrong, warn)] for one show. Returns (action, conf, summary, extra) or None
    when the rules don't settle it (then the AI plans, and its delete choices still go through delete_allowed)."""
    post = [x for x in rows_ev if x[0].get("stage") == "post_hash"]
    if not post or len(post) != len(rows_ev):
        return None
    if any(any(w.startswith("link_suspect") for w in x[3]) for x in post):
        x = next(x for x in post if any(w.startswith("link_suspect") for w in x[3]))
        w = next(w for w in x[3] if w.startswith("link_suspect"))
        return ("manual_review", 50, f"[Evidence] Don't delete: {w.split(': ', 1)[1]}. Shoko's link for this file looks wrong; fix the link in Shoko first.", {})
    if all(any(w.startswith("agrees") for w in wn) for _, _, _, wn in post):
        w = next(w for w in post[0][3] if w.startswith("agrees"))
        return ("dismiss_alt_order", 90, f"[Evidence] False alarm: {w.split(': ', 1)[1]}. Keep the file.", {})
    if all(is_date_only(r, ev) for r, ev, _, _ in post):
        return ("dismiss_alt_order", 92, "[Evidence] Only the air date differs: the episode number matches and the runtime fits, so the file is in the right slot.", {})
    # A file that is right for an EMPTY slot elsewhere in the same show is misplaced, not wrong: move it.
    # Checked before deleting (Cheat Skill: the TV special sat in S01E01 while S00E01 was empty; the hash and
    # runtime "wrong" signals only prove it isn't S01E01).
    empty_moves = [x for x in post if x[1].get("target_state") == "empty"]
    if empty_moves and len(empty_moves) < len(post):
        # one file to move and one to delete: the move goes first, by itself, and the rest is planned next time (Terra
        # Formars: a file whose own slot was empty was up for deletion because the show had a real duplicate as well)
        first = decide(empty_moves)
        if first:
            return first[:3] + (dict(first[3], audit_keys=[x[0]["audit_key"] for x in empty_moves if x[0].get("audit_key")]),)
    if empty_moves and len(empty_moves) == len(post):
        # every file tied to its episode by AniDB's hash: the move is certain, and moving loses nothing (Saint Seiya:
        # a fan pack's own 'S02' was 1986 episodes 16-31, which Sonarr filed under the Asgard season)
        def _hashed(r):
            try:
                return bool(r.get("shoko_file_id")) and _link_source(int(r["shoko_file_id"])) == "anidb_hash"
            except Exception:
                return False
        conf = 95 if all(_hashed(r) for r, _, _, _ in post) else 88
        return ("remap_show", conf, f"[Evidence] {empty_moves[0][1]['target_slot']} is empty and this file belongs there: move it (remap), don't delete it. Then re-search the slot it leaves.", {"remap": True})
    # A file that belongs in a slot already holding a copy of the same episode: keep the better copy in the right
    # slot (Honey and Clover: 'Hachimitsu to Clover II - 12' BD sat in special S00E01 while S02E12 had a DVD copy)
    occupied = [x for x in post if x[1].get("target_state") in ("same_episode", "unknown_file") and x[1].get("target_file") and x[1].get("file_name")
                and x[0].get("arr_type") == "sonarr" and x[0].get("arr_file_id")]
    if occupied and len(occupied) == len(post) and len(occupied) <= 3:
        upgrades, drops, lines, sure = [], [], [], True

        def _grp(n):
            m = re.search(r"-([A-Za-z0-9]+)(?:\.[a-z0-9]{2,4})?$", str(n or "").strip()) or re.match(r"\s*\[([^\]]+)\]", str(n or "").rsplit("/", 1)[-1])
            return m.group(1).lower() if m else ""
        for row, ev, _, _ in occupied:
            known = ev.get("target_state") == "same_episode"
            mine = (audio_rank(ev["file_name"]), quality_rank(ev["file_name"]), ev.get("file_size") or 0)
            theirs = (audio_rank(ev["target_file"]["name"]), quality_rank(ev["target_file"]["name"]), ev["target_file"].get("size") or 0)
            if mine > theirs:
                upgrades.append({"audit_key": row["audit_key"], "occupant_ef_id": ev["target_file"]["ef_id"], "arr_file_id": int(row["arr_file_id"])})
                # a hash-proven copy replacing a worse one is what any Sonarr upgrade does: safe even when Shoko
                # never hashed the occupant
                lines.append(f"{ev['target_slot']}: this copy is better, it replaces {ev['target_file']['name'][:60]}")
            else:
                drops.append({"audit_key": row["audit_key"], "arr_file_id": int(row["arr_file_id"])})
                # deleting the proven copy keeps the unverified one: only sure when it is the same group's release
                if not known and not (_grp(ev["file_name"]) and _grp(ev["file_name"]) == _grp(ev["target_file"]["name"])):
                    sure = False
                lines.append(f"{ev['target_slot']} already has the better copy: delete this one")
        proven = all(x[1].get("target_state") == "same_episode" for x in occupied)
        return ("sort_duplicates", 92 if (proven or sure) else 85,
                ("[Evidence] The file is that episode (AniDB hash) and its slot already holds a copy" if proven else
                 "[Evidence] The file is that episode (AniDB hash); its slot holds a file Shoko doesn't know, filed there by Sonarr") + ": "
                + "; ".join(lines) + ". The special's slot is left empty and monitored.", {"upgrades": upgrades, "drops": drops})
    targets = [x for x in post if x[0].get("arr_file_id")]
    if 1 <= len(targets) <= 3 and all(delete_allowed(x[2]) for x in targets):
        numbering = [w for x in targets for w in x[3] if w.startswith("numbering")]
        repeat = any(x[1].get("repeat") for x in targets)
        lbl = targets[0][0].get("target_label", "")[:70]
        sig = "; ".join(targets[0][2])
        # a repeat of a release that names another season in words ('Regenesis 2nd Season') is now stopped at grab
        # time (season rule), so searching again is safe: delete and re-search, don't give up on the episode
        rel_name = (targets[0][1].get("release") or {}).get("name") or ""
        sw = re.search(r"(?i)\b(\d{1,2})(?:st|nd|rd|th)\s+season\b|\bseason\s+(\d{1,2})\b", rel_name)
        slot = targets[0][1].get("slot")
        if repeat and not numbering and sw and slot and int(next(g for g in sw.groups() if g)) != int(slot[0]):
            repeat = False
        # AniDB's hash says it is an episode you have: that release is remembered and not taken again, so another one may
        # be looked for (this used to give the episode up, at a confidence nothing acted on)
        if repeat and not numbering and all(x[1].get("target_state") == "same_episode" and x[1].get("link_source") == "anidb_hash" for x in targets):
            repeat = False
        if (numbering or repeat) and targets[0][0].get("arr_type") == "sonarr":
            why = numbering[0].split(": ", 1)[1] if numbering else "the same wrong episode came back after the last search"
            return ("delete_unmonitor", 88, f"[Evidence: {sig}] Delete, blocklist and unmonitor {lbl}: {why}. Grab this episode by hand (pick a release named SxxEyy) and turn monitoring back on.",
                    {"blocklist": True})
        if targets[0][0].get("arr_type") == "radarr" and repeat and delete_allowed(targets[0][2]):
            return ("manual_review", 60, f"[Evidence: {sig}] Radarr downloaded the wrong movie again. Delete it, then use Interactive Search (or Manual Import for a pack) to pick the right one.", {})
        return ("delete_blocklist_search", 90, f"[Evidence: {sig}] Delete, blocklist and re-search {lbl}.", {})
    return None


def as_lines(ev, wrong, warn, row):
    """Short human-readable evidence lines for the UI and the Debug Report."""
    out = [f"{(row.get('target_label') or '')[:60]}"]
    fm, em, sm = ev.get("file_min"), ev.get("shoko_ep_min"), ev.get("slot_min")
    parts = [f"file {fm:.0f} min" if fm else "file length unknown"]
    if em:
        parts.append(f"Shoko episode {em:.0f} min")
    if sm:
        parts.append(f"slot ~{sm:.0f} min" + ("" if ev.get("slot_min_reliable") else " (series average, not used)"))
    out.append("Runtime: " + ", ".join(parts))
    if ev.get("link_source"):
        out.append("Shoko link: " + ("AniDB hash" if ev["link_source"] == "anidb_hash" else "made by this app (no AniDB hash)"))
    rel = ev.get("release") or {}
    if rel.get("name"):
        num = f" (S{rel['season']:02d}E{rel['episode']:02d})" if rel.get("season") is not None else (f" (absolute {rel['episode']})" if rel.get("episode") is not None else "")
        out.append(f"Release: {rel['name'][:80]}{num}")
    if ev.get("target_slot"):
        st = {"same_episode": "already holds this episode", "empty": "is empty", "other_file": "holds a different file",
              "unknown_file": "holds a file Shoko doesn't know", "unknown": "unknown"}.get(ev.get("target_state"), "?")
        tf = ev.get("target_file") or {}
        if tf.get("name"):
            st += f" ({str(tf['name']).rsplit('/', 1)[-1][-70:]})"
        out.append(f"Target {ev['target_slot']}: {st}")
    out.append(f"Wrong-file signals: {len(wrong)}" + (" (" + "; ".join(w.split(':', 1)[0] for w in wrong) + ")" if wrong else "") + (" - enough to delete" if delete_allowed(wrong) else " - not enough to delete as a wrong file"))
    out += [f"Warning: {w.split(': ', 1)[1]}" for w in warn]
    return out
