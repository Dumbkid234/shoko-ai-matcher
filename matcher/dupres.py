"""Duplicate resolver: a new file proposed for an episode that already has a file.

The same episode can arrive twice, typically when two Sonarr series list the same specials (The Fruit of Grisaia
S00E14-16 and Grisaia: Phantom Trigger S00E01-03 are the same three OVAs). One copy is kept: the better one by your
profile (audio first, then resolution and source, then size). The other is deleted in Sonarr and its slot unmonitored,
so it isn't downloaded again; when the new copy wins, it is linked in Shoko first.

It acts on its own (Auto-Guard) only when the match is proven: the existing copy is linked by AniDB's hash, the new
file's Sonarr slot carries that same episode's title, and both copies sit in Sonarr slots it can unmonitor. Anything
less is left for a click on "Resolve Duplicate".
"""
import json
import os
import re
import time

from . import arrs, audit, clients, config, db, evidence, http_pool, parser


def _rank(path, size, file_id=None):
    """(audio, (resolution, source), size). Audio from the file's real tracks when Shoko has MediaInfo, else its name."""
    name = os.path.basename(str(path or "").replace("\\", "/"))
    au = None
    if file_id:
        try:
            au = evidence.audio_rank_tracks((clients.shoko_mediainfo(file_id) or {}).get("audio_langs"))
        except Exception:
            au = None
    return (evidence.audio_rank(name) if au is None else au, evidence.quality_rank(path), int(size or 0))


def _shoko_file(fid):
    return http_pool.shoko_req("GET", f"/api/v3/File/{int(fid)}?include=XRefs", timeout=20) or {}


def _path(f):
    return ((f.get("Locations") or [{}])[0]).get("RelativePath") or ""


def _hash_linked(f, eid):
    """The file is linked to the episode by AniDB's hash (not by this app's own match)."""
    if evidence._link_source(int(f["ID"])) != "anidb_hash":
        return False
    return any(int(e.get("ID") or 0) == int(eid) for b in f.get("SeriesIDs") or [] for e in b.get("EpisodeIDs") or [])


def plan(file_id, arr_idx=None):
    """-> dict describing what to keep and what to remove, or None when this isn't a resolvable duplicate."""
    with db.db_conn() as c:
        p = c.execute("SELECT * FROM proposals WHERE file_id=? AND status='pending' AND reason LIKE '[DUPLICATE%'", (int(file_id),)).fetchone()
    if not p:
        return None
    p = dict(p)
    eids = json.loads(p.get("episode_ids_json") or "[]")
    if len(eids) != 1:
        return None
    eid = int(eids[0])
    ep = http_pool.shoko_req("GET", f"/api/v3/Episode/{eid}?includeFiles=true", timeout=20) or {}
    others = [f for f in ep.get("Files") or [] if int(f.get("ID") or 0) != int(file_id)]
    if len(others) != 1:
        return None   # two or more existing copies: a person should look
    new_f, old_f = _shoko_file(file_id), _shoko_file(others[0]["ID"])
    new_path, old_path = _path(new_f) or p.get("rel_path") or "", _path(old_f)
    arr_idx = arr_idx or clients.ArrIndex()
    def hint(path, arr="sonarr"):
        fn = os.path.basename(path.replace("\\", "/"))
        h = arr_idx.lookup(path, fn, parser.extract_path_ids(path)) or {}
        return h if h.get("arr") == arr and (h.get("arr_file_id") or arr == "radarr") else None
    new_h, old_h = hint(new_path), hint(old_path)
    new_rank, old_rank = _rank(new_path, new_f.get("Size"), file_id), _rank(old_path, old_f.get("Size"), others[0]["ID"])
    old_where = "radarr" if (not old_h and hint(old_path, "radarr")) else ("unmanaged" if not old_h and not (arr_idx.lookup(old_path, os.path.basename(old_path.replace("\\", "/")), parser.extract_path_ids(old_path)) or {}).get("arr") else "")
    if new_h and old_where:
        # Also a copy you placed yourself outside Sonarr/Radarr (the hchcsen Reconguista in G film remuxes in /Anime):
        # it stays untouched, Sonarr's extra copy goes.
        # The other copy is the film in Radarr (Gundam Reconguista in G Movie II: a Sonarr S00E12 encode next to
        # Radarr's BD remux). Films live in Radarr: the Sonarr copy goes when Radarr's is at least as good.
        if old_rank < new_rank:
            return None   # Sonarr's copy is better: a person decides (or Radarr upgrades)
        ep_title = ((ep.get("AniDB") or {}).get("Title") or ep.get("Name") or "").strip()
        slot = f"S{int(((new_h.get('episodes') or [{}])[0]).get('season') or 0):02d}E{int(((new_h.get('episodes') or [{}])[0]).get('episode') or 0):02d}"
        gb = lambda n: f"{int(n or 0) / 1e9:.1f} GB"
        why = (f"Keep {'Radarr' if old_where == 'radarr' else 'your own'} copy {os.path.basename(old_path)[:90]} ({gb(old_f.get('Size'))}); "
               f"remove {new_h.get('title')} {slot} ({os.path.basename(new_path)[:70]}, {gb(new_f.get('Size'))}) and unmonitor that slot"
               + (": films live in Radarr." if old_where == "radarr" else ": the episode is already in your library."))
        return {"file_id": int(file_id), "episode_id": eid, "keep_new": False, "strong": _hash_linked(old_f, eid),
                "drop_arr_file_id": int(new_h["arr_file_id"]), "drop_series": new_h.get("title"), "drop_slot": slot,
                "drop_path": new_path, "why": why,
                "evidence": {"episode_title": ep_title, "existing_in": old_where, "existing_hash_linked": _hash_linked(old_f, eid)}}
    if not new_h or not old_h:
        return None   # both copies must be Sonarr files (so the removed one's slot can be unmonitored)
    ep_title = ((ep.get("AniDB") or {}).get("Title") or ep.get("Name") or "").strip()
    new_slot_title = ((new_h.get("episodes") or [{}])[0]).get("title") or ""
    old_slot_title = ((old_h.get("episodes") or [{}])[0]).get("title") or ""
    title_ok = bool(ep_title and parser.norm_title(ep_title) not in ("", "complete movie")
                    and (parser.titles_genuinely_match(ep_title, new_slot_title) or parser.titles_genuinely_match(ep_title, os.path.basename(new_path))))
    keep_new = new_rank > old_rank
    # The slot's title says what Sonarr thinks the new file is, not what it is: enough to drop an unproven extra copy,
    # never enough to delete on its own the copy AniDB's hash proves. A better new copy waits for a click.
    strong = title_ok and _hash_linked(old_f, eid) and not keep_new
    drop_h, drop_path, drop_size = (old_h, old_path, old_f.get("Size")) if keep_new else (new_h, new_path, new_f.get("Size"))
    keep_path, keep_size = (new_path, new_f.get("Size")) if keep_new else (old_path, old_f.get("Size"))
    slot = lambda h: f"S{int(((h.get('episodes') or [{}])[0]).get('season') or 0):02d}E{int(((h.get('episodes') or [{}])[0]).get('episode') or 0):02d}"
    gb = lambda n: f"{int(n or 0) / 1e9:.1f} GB"
    why = (f"Keep {os.path.basename(keep_path)[:90]} ({gb(keep_size)}); remove {drop_h.get('title')} {slot(drop_h)} "
           f"({os.path.basename(drop_path)[:70]}, {gb(drop_size)}) and unmonitor that slot.")
    return {"file_id": int(file_id), "episode_id": eid, "keep_new": keep_new, "strong": strong,
            "drop_arr_file_id": int(drop_h["arr_file_id"]), "drop_series": drop_h.get("title"), "drop_slot": slot(drop_h),
            "drop_path": drop_path, "why": why,
            "evidence": {"episode_title": ep_title, "new_slot_title": new_slot_title, "old_slot_title": old_slot_title,
                         "existing_hash_linked": _hash_linked(old_f, eid)}}


def apply(pl):
    """Carry out a plan: link the new copy if it is the keeper, then delete the other one in Sonarr and unmonitor
    its slot. -> message"""
    with db.db_conn() as c:
        row = c.execute("SELECT * FROM proposals WHERE file_id=?", (pl["file_id"],)).fetchone()
    if not row:
        raise RuntimeError("proposal is gone")
    from . import engine
    if audit.users_own_file("sonarr", pl["drop_arr_file_id"]):
        raise RuntimeError("that copy came from one of your own folders (or can't be shown to be a download): never deleted automatically")
    if pl["keep_new"]:
        engine.approve_proposal_row(row)
    msg = audit.delete_arr_bad_file("sonarr", pl["drop_arr_file_id"], trigger_search=False, blocklist=False, unmonitor=True)
    with db.db_conn() as c:
        c.execute("UPDATE proposals SET status=?, reason=?, updated_at=CURRENT_TIMESTAMP WHERE file_id=?",
                  ("approved" if pl["keep_new"] else "ignored", f"[DUPLICATE RESOLVED] {pl['why']}", pl["file_id"]))
    config.diag_log("DUP_RESOLVE", f"{pl['why']} | {msg}")
    return f"{pl['why']} {msg}"


def auto_resolve():
    """Auto-Guard pass: resolve every pending duplicate whose match is proven. -> (resolved, left)"""
    with db.db_conn() as c:
        fids = [r["file_id"] for r in c.execute("SELECT file_id FROM proposals WHERE status='pending' AND reason LIKE '[DUPLICATE%'")]
    if not fids:
        return 0, 0
    arr_idx, done, left = clients.ArrIndex(), 0, 0
    for fid in fids[:20]:
        try:
            pl = plan(fid, arr_idx)
            if pl and pl["strong"]:
                apply(pl)
                done += 1
            else:
                left += 1
        except Exception as ex:
            print(f"[WARN] Duplicate resolve #{fid}: {ex}")
            left += 1
    return done, left


# ------------------------------------------------------------------------------------------------ Shoko's own lists
def _arr_of(rel_path, arr_idx):
    """'sonarr' / 'radarr' with the arr hint, or ('', {}) for a file outside both (one you placed yourself)."""
    fn = os.path.basename(str(rel_path or "").replace("\\", "/"))
    h = arr_idx.lookup(rel_path, fn, parser.extract_path_ids(rel_path)) or {}
    return (h.get("arr") or ""), h


def _place_rel(file_id, place_id):
    f = _shoko_file(file_id)
    for loc in f.get("Locations") or []:
        if int(loc.get("ID") or 0) == int(place_id):
            return loc.get("RelativePath") or ""
    return _path(f)


def _different_cut(red, kept_files):
    """Shoko's Release Management marks a file redundant whenever another release covers the same AniDB episode.
    Often that is another cut, not a copy: the film next to its three TV parts (Psycho-Pass 3 First Inspector S00E19
    vs 'Ziggurat Capture' parts; Burn the Witch S00E02 vs S01E01-03), or a film AniDB ties to two TV episodes
    (Ghost in the Shell Arise Border 1 = Alternative Architecture E3-E4). -> reason or ''"""
    eps = {(e["Type"], e["Number"]) for e in red.get("Episodes") or []}
    regular = {x for x in eps if x[0] == "Episode"}
    over = [f for f in kept_files if regular & {(e["Type"], e["Number"]) for e in f.get("Episodes") or []}]
    if len(regular) > 1:
        return f"it covers {len(regular)} episodes in one file (a compilation or film)"
    if len(over) > 1:
        return f"the other release splits the same episode over {len(over)} files (parts of a film)"
    if over and {(e["Type"], e["Number"]) for e in over[0].get("Episodes") or []} != eps:
        return "the other release's file covers a different set of episodes"
    return ""


MAX_COPIES_PER_SERIES = 3      # more second copies than this in one series is a whole release: left for you


def _slot_episodes(h):
    """Sonarr's episodes that hold this file (the index entry carries numbers and titles, not ids). -> [episode]"""
    try:
        sid, fid = int(h.get("sonarr_series_id") or 0), int(h.get("arr_file_id") or 0)
        if not sid or not fid:
            return []
        eps = config.ttl_cached(f"sonarr_eps:{sid}", 600, lambda: http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=60) or [])
        return [e for e in eps if int(e.get("episodeFileId") or 0) == fid]
    except Exception:
        return []


def _in_wrong_slot(shoko_ep_id, h):
    """The Sonarr slot a file sits in is not the file's own episode: Shoko's TVDB link for the episode the hash proves
    and the slot's TVDB episode differ. Unknown -> False. -> bool"""
    try:
        e = http_pool.shoko_req("GET", f"/api/v3/Episode/{int(shoko_ep_id)}", timeout=15) or {}
        shoko_tvdb = {int(x) for x in ((e.get("IDs") or {}).get("TvDB") or []) if x}
        slot_tvdb = {int(x.get("tvdbId") or 0) for x in _slot_episodes(h)} - {0}
        return bool(shoko_tvdb and slot_tvdb and not (shoko_tvdb & slot_tvdb))
    except Exception:
        return False


def _absolute_special(h):
    """The slot is a special that TVDB gives an absolute number (One-Punch Man S00E04 is number 8). Sonarr's own search then
    takes every 'One Punch Man - 08' for it, so searching it again or marking the release failed (which searches too)
    fetched regular episode 8 three times in two hours. The Hunter looks for it by its title. -> [episode ids] or []"""
    try:
        eps = _slot_episodes(h)
    except Exception:
        return []
    return [int(e["id"]) for e in eps] if len(eps) == 1 and int(eps[0].get("seasonNumber") or 0) == 0 and eps[0].get("absoluteEpisodeNumber") else []


def _slot_refilled(rel):
    """This Sonarr slot (same folder, same SxxEyy) already had a file deleted twice in the last 7 days. -> bool"""
    m = re.search(r"\bS(\d{2})E(\d{2,4})\b", os.path.basename(rel or ""))
    if not m:
        return False
    try:
        with db.db_conn() as c:
            rows = c.execute("SELECT path FROM delete_log WHERE ts > ?", (time.time() - 7 * 86400,)).fetchall()
    except Exception:
        return False
    folder = os.path.basename(os.path.dirname(rel or ""))
    return sum(1 for r in rows if folder and folder in (r[0] or "") and f"S{m.group(1)}E{m.group(2)}" in os.path.basename(r[0] or "")) >= 2


def give_back_slots(dry=False):
    """Regular episodes that were switched off here because the wrong file kept coming, and that have none: wanted again,
    once each. -> [label]"""
    done = set(json.loads(db.get_setting("slots_given_back", "[]") or "[]"))
    with db.db_conn() as c:
        rows = {(m.group(1), int(m.group(2)), int(m.group(3))) for r in c.execute("SELECT path FROM delete_log WHERE arr='sonarr' AND caller LIKE 'shoko_release_pass%'")
                for m in [re.search(r"\[tvdb-(\d+)\].*?\bS(\d{2})E(\d{2,4})\b", r[0] or "")] if m}
    want = {k for k in rows if k[1] > 0 and "%s:%s:%s" % k not in done}
    if not want:
        return []
    out = []
    for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
        mine = {k[1:] for k in want if k[0] == str(s.get("tvdbId"))}
        if not mine or not s.get("monitored"):
            continue
        eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(s['id'])}", timeout=60) or []
        on = {int(e["seasonNumber"]) for e in eps if e.get("hasFile")}
        for e in eps:
            if (int(e["seasonNumber"]), int(e["episodeNumber"])) in mine and not e.get("hasFile") and not e.get("monitored") and int(e["seasonNumber"]) in on:
                if not dry:
                    arrs.monitor([int(e["id"])], True)
                out.append(f"{s['title']} S{int(e['seasonNumber']):02d}E{int(e['episodeNumber']):02d}")
    if not dry:
        db.set_setting("slots_given_back", json.dumps(sorted(done | {"%s:%s:%s" % k for k in want})))
        if out:
            config.diag_log("DUP_RESOLVE", "Wanted again: " + ", ".join(out[:20]))
    return out


def shoko_release_pass(dry=False):
    """Works through Shoko's 'Release Management' and 'Duplicate Files' lists, the way you would:
      * a file Shoko calls redundant that is really another cut is marked a variation in Shoko, so Shoko never
        auto-deletes it (and stops listing it);
      * a real second copy that sits in Sonarr is deleted there and its slot unmonitored, when Shoko's hash proves
        it and the copy kept ranks at least as high (audio from the real tracks, then quality, then size);
      * the same file at two locations, one of them a folder you placed yourself (or Radarr's film), loses the
        Sonarr location (SEED Destiny Special Edition II: your hchcsen folder and Sonarr's S00E04).
    Anything else is left listed. -> (summary, lines)"""
    arr_idx, lines, marked, removed, left = clients.ArrIndex(), [], 0, 0, 0
    try:
        lines += [f"{x}: wanted again" for x in give_back_slots(dry)]
    except Exception as ex:
        lines.append(f"Slots to give back: {str(ex)[:80]}")
    try:
        series = (http_pool.shoko_req("GET", "/api/v3/ReleaseManagement/Series?pageSize=200", timeout=60) or {}).get("List") or []
    except Exception as ex:
        series = []
        lines.append(f"Release Management unavailable: {str(ex)[:80]}")
    for s in series:
        # every listed series is looked at: SEED is listed with 47 redundant files though Shoko reports neither
        # files to auto-delete nor redundant candidates
        try:
            det = http_pool.shoko_req("GET", f"/api/v3/ReleaseManagement/Series/{int(s['SeriesID'])}", timeout=60) or {}
        except Exception:
            continue
        cands = det.get("Candidates") or []
        if not cands:
            continue
        kept = [f for f in cands[0].get("Files") or [] if not f.get("IsRedundant")]
        real = sum(1 for c in cands[1:] for f in c.get("Files") or [] if f.get("IsRedundant") and not _different_cut(f, kept))
        whole = real > MAX_COPIES_PER_SERIES
        if whole and all(str(c.get("Resolution") or "") == str(cands[0].get("Resolution") or "") for c in cands[1:]):
            # a whole second release of the show at the same resolution: which one Sonarr should manage is your
            # call, never a bulk delete (another resolution is marked a variation below)
            lines.append(f"{s['SeriesTitle']}: left for you: {real} files are a whole second release")
            left += real
        for c in cands[1:]:
            # a whole second release at another resolution is a second version of the show you keep on purpose
            # (SEED and SEED Destiny: the 480p broadcast-era Blu-ray beside the 1080p HD Remaster, your call to keep
            # both): every file of it is marked a variation, nothing is deleted
            other_version = whole and (c.get("Resolution") or "") and cands[0].get("Resolution") \
                and str(c.get("Resolution")) != str(cands[0].get("Resolution"))
            for red in [f for f in c.get("Files") or [] if f.get("IsRedundant")]:
                name = os.path.basename(red.get("AbsolutePath") or "")
                why = _different_cut(red, kept) or (f"a whole {c.get('Resolution')} release beside the "
                                                    f"{cands[0].get('Resolution')} one: a second version kept on purpose" if other_version else "")
                if why:
                    if not dry:
                        http_pool.shoko_req("PUT", f"/api/v3/File/{int(red['VideoLocalID'])}/Variation?value=true", timeout=20)
                    marked += 1
                    lines.append(f"{s['SeriesTitle']}: kept {name[:80]} (marked a variation: {why})")
                    continue
                # a real second copy of the same single episode
                if whole:
                    continue
                k = next((f for f in kept if {(e["Type"], e["Number"]) for e in f.get("Episodes") or []}
                          == {(e["Type"], e["Number"]) for e in red.get("Episodes") or []}), None)
                rel = _place_rel(red["VideoLocalID"], red["PlaceID"])
                arr, h = _arr_of(rel, arr_idx)
                eid = None
                try:
                    sf = _shoko_file(red["VideoLocalID"])
                    eid = next((int(e["ID"]) for b in sf.get("SeriesIDs") or [] for e in b.get("EpisodeIDs") or []), None)
                except Exception:
                    pass
                ok = (k and arr == "sonarr" and h.get("arr_file_id") and eid
                      and _hash_linked(_shoko_file(red["VideoLocalID"]), eid) and _hash_linked(_shoko_file(k["VideoLocalID"]), eid)
                      and _rank(_place_rel(k["VideoLocalID"], k["PlaceID"]), k.get("FileSize"), k["VideoLocalID"])
                      >= _rank(rel, red.get("FileSize"), red["VideoLocalID"]))
                if ok and audit.users_own_file("sonarr", h["arr_file_id"]):
                    ok = False   # one of your own files: left for you
                if ok:
                    # the copy sat in another episode's slot (Sonarr filed '[HorribleSubs] Iron-Blooded Orphans - 26',
                    # season 2 episode 1, as the Urdr-Hunt special; '[SCY] Guilty Crown - 01' as 'Lost Christmas'): that
                    # slot stays wanted, the release is blocklisted so Sonarr doesn't grab it again, the slot searched
                    wrong = _in_wrong_slot(eid, h)
                    by_hunter = _absolute_special(h) if wrong else []
                    if wrong and not by_hunter and _slot_refilled(rel):
                        # Sonarr keeps filing the same episode into this slot from other postings (TVDB gives the
                        # Urdr-Hunt special the absolute number 26, so every 'Iron-Blooded Orphans - 26' lands there):
                        # searching again only repeats it: the slot stays wanted, but only the Hunter looks. It used to go off,
                        # and Berserk (2016) S01E11 was given up that way after two files of the 1997 series
                        by_hunter = [int(e["id"]) for e in _slot_episodes(h)]
                    if not dry and by_hunter:
                        audit.delete_arr_bad_file("sonarr", h["arr_file_id"], trigger_search=False, blocklist=False)
                        arrs.monitor(by_hunter, True)
                    elif not dry:
                        audit.delete_arr_bad_file("sonarr", h["arr_file_id"], trigger_search=wrong, blocklist=wrong, unmonitor=not wrong)
                    removed += 1
                    lines.append(f"{s['SeriesTitle']}: removed the second copy {name[:80]} in Sonarr (kept {os.path.basename(k.get('AbsolutePath') or '')[:60]}); "
                                 + ("it sat in another episode's slot: the Hunter looks for the right one" if by_hunter else
                                    "it sat in another episode's slot: blocklisted, slot searched again" if wrong else "slot unmonitored"))
                else:
                    left += 1
                    lines.append(f"{s['SeriesTitle']}: left for you: {name[:80]}")
    # the same file at several locations
    try:
        dups = http_pool.shoko_req("GET", "/api/v3/DuplicateFiles/Episodes?pageSize=200", timeout=60) or {}
    except Exception:
        dups = {}
    for e in dups.get("List") or []:
        for f in e.get("Files") or []:
            locs = [(l, *_arr_of(l.get("RelativePath") or "", arr_idx)) for l in f.get("Locations") or []]
            sonarr = [(l, h) for l, a, h in locs if a == "sonarr" and h.get("arr_file_id")]
            others = [l for l, a, h in locs if a != "sonarr"]
            if len(sonarr) == len(locs) >= 2 and not any(l.get("IsSymbolicLink") for l, _, _ in locs):
                # the same file in two Sonarr slots (Gundam 00: Special Edition II 'End of World' in S00E02 and in
                # S00E05 'Celestial Being Character Second Season Preview'): it stays in the slot whose title is the
                # episode Shoko knows it to be; the other slot is another real episode, so it stays monitored
                ep_title = str(e.get("Name") or "")
                names = [ep_title] if parser.norm_title(ep_title) not in ("", "ova", "special", "episode 1", "movie", "complete movie") else []
                try:   # AniDB calls a one-episode OVA 'OVA': the series name carries the real title
                    sr = http_pool.shoko_req("GET", f"/api/v3/Series/{int((e.get('IDs') or {}).get('ParentSeries') or 0)}", timeout=20) or {}
                    names += [sr.get("Name") or ""] + [t.get("Name") or "" for t in sr.get("Titles") or []][:12]
                except Exception:
                    pass
                def fits_name(slot):
                    ns = parser.norm_title(slot)
                    return bool(ns) and any(parser.titles_genuinely_match(n, slot) or (len(ns) >= 8 and ns in parser.norm_title(n))
                                            for n in names if n)
                fits = [(l, h) for l, h in sonarr if any(fits_name(str(x.get("title") or "")) for x in h.get("episodes") or [])]
                tvdb_eps = {int(x) for x in ((e.get("IDs") or {}).get("TvDB") or []) if x}
                if len(fits) != 1 and tvdb_eps:
                    # or by the episode's TVDB id, which Shoko links: Bakuman 'Yay and Nay' is TVDB's S01E25 'Yes and
                    # No', not S01E03 'Parent and Child' (titles differ between AniDB and TVDB)
                    def tvdb_of(h):
                        return {int(x.get("tvdbId") or 0) for x in _slot_episodes(h)}
                    by_id = [(l, h) for l, h in sonarr if tvdb_of(h) & tvdb_eps]
                    if len(by_id) == 1:
                        fits = by_id
                if len(fits) != 1:
                    # or by length: the slot whose runtime is the file's (a 92-minute film is not a 3-minute preview)
                    try:
                        hh, mm, ss = str(e.get("Duration") or "0:0:0").split(".")[0].split(":")
                        dur = int(hh) * 60 + int(mm) + int(ss) / 60
                    except Exception:
                        dur = 0
                    def rt(h):
                        eps = _slot_episodes(h)
                        return int((eps[0] if eps else {}).get("runtime") or 0)
                    fits = [(l, h) for l, h in sonarr if dur and rt(h) and abs(rt(h) - dur) <= max(5, 0.15 * dur)]
                if len(fits) == 1:
                    for l, h in sonarr:
                        if l is fits[0][0] or audit.users_own_file("sonarr", h["arr_file_id"]):
                            continue
                        if not dry:
                            audit.delete_arr_bad_file("sonarr", h["arr_file_id"], trigger_search=True, blocklist=False, unmonitor=False)   # its real episode is still wanted (Bakuman S01E03)
                        removed += 1
                        lines.append(f"Same file in two Sonarr slots: removed it from {os.path.basename(l.get('RelativePath') or '')[:90]} "
                                     f"(it is '{ep_title[:50]}', kept in {os.path.basename(fits[0][0].get('RelativePath') or '')[:60]})")
                    continue
            if not sonarr or not others or any(l.get("IsSymbolicLink") for l, _, _ in locs):
                left += 1
                continue
            for l, h in sonarr:
                if audit.users_own_file("sonarr", h["arr_file_id"]):
                    left += 1
                    continue
                # the slot is this file's own episode only when its TVDB episode is the one Shoko links; otherwise it is
                # a wrong grab ('Gundam-san S00E06' in Mobile Suit Gundam's S00E06 'The Impression of First Gundam'):
                # the slot stays wanted, the release is blocklisted and the real episode searched
                shoko_tvdb = {int(x) for x in ((e.get("IDs") or {}).get("TvDB") or []) if x}
                slot_tvdb = {int(x.get("tvdbId") or 0) for x in _slot_episodes(h)} - {0}
                wrong_slot = bool(shoko_tvdb and slot_tvdb and not (shoko_tvdb & slot_tvdb))
                if not dry:
                    audit.delete_arr_bad_file("sonarr", h["arr_file_id"], trigger_search=wrong_slot, blocklist=wrong_slot, unmonitor=not wrong_slot)
                removed += 1
                lines.append(f"Same file twice: removed Sonarr's {os.path.basename(l.get('RelativePath') or '')[:80]} "
                             f"(kept {os.path.basename(others[0].get('RelativePath') or '')[:70]}); "
                             + ("it was in the wrong slot: slot searched again" if wrong_slot else "slot unmonitored"))
    summary = f"Shoko releases: {marked} other cut(s) marked as variations, {removed} second cop(ies) removed" + (f", {left} left for you" if left else "")
    if marked or removed:
        config.diag_log("DUP_RESOLVE", summary + " | " + " ; ".join(lines[:6]))
    return summary, lines
