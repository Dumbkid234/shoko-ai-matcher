"""SeaDex upgrader: bring library releases up to SeaDex's recommended release, preferring dual audio.

For each library series (a few per run, least recently checked first):
  1. AniDB -> AniList -> the SeaDex entry (its releases, which are 'Best', which carry an English dub, file sizes, notes).
  2. What the library holds is known exactly: a SeaDex release is in the library when its file sizes are (Shoko knows
     every file's size). The audio languages say whether the library copy is dual audio.
  3. The target: a dual-audio release over one without (the goal is best release *and* an English dub), SeaDex 'Best'
     over 'Alt', public trackers only. A library copy with a dub is never swapped for one without. When two releases
     tie, or SeaDex's notes warn about the pick, the LLM reads the notes and chooses (or says keep).
  4. The exact torrent is found through Prowlarr by its info hash (or its Nyaa page): never a look-alike.
  5. Sonarr/Radarr must map it to this show's episodes (or this movie), then it is pushed: the quality profile
     (TRaSH custom formats: BD tiers, dual audio 1301, minimum 100) has the final say on whether it is an upgrade.
Every decision is logged (seadex_log) and shown in the debug report.
"""
import json
import re as _re
import time
import urllib.parse

from . import config, db, http_pool, mappings, parser

CHECK_PER_RUN = 60          # SeaDex entries compared with the library per run (SeaDex lookups are cheap)
SEARCH_PER_RUN = 8          # Prowlarr searches per run (each one queries every indexer)
MAX_GB_PER_RUN = 300        # download size sent per run at most
MAX_GB_PER_RELEASE = 200    # bigger packs (a 150-episode BD remux) are left for you to decide
DOWNLOAD_HEADROOM_GB = 400  # the download disk keeps at least this much free after the grab
RECHECK_DAYS = 30           # a series is compared again after this long (SeaDex picks change)
PUSHED_RECHECK_DAYS = 10    # after a push: let it download and import before looking again
_DAY = 86400
_RE_TVDB = _re.compile(r"\[tvdb-(\d+)\]", _re.I)
_RE_IMDB = _re.compile(r"\[imdbid-(tt\d+)\]", _re.I)
_RE_SLOT = _re.compile(r"\bS(\d{1,2})E(\d{1,4})\b", _re.I)
_RE_NYAA = _re.compile(r"nyaa\.si/view/(\d+)", _re.I)
_RE_NOTE_WARN = _re.compile(r"\b(incomplete|missing|broken|bad|avoid|issue|problem|desync|out of sync|mistimed|"
                            r"censored|wrong|only (?:covers|has)|lacks?|no (?:eng|english|dub|subs))\b", _re.I)


def _ensure_table():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS seadex_log (anidb_id INTEGER PRIMARY KEY, name TEXT, checked_at INTEGER, "
                  "status TEXT, detail_json TEXT, pushed_title TEXT, pushed_at INTEGER)")


# ------------------------------------------------------------------------------------------------ SeaDex
def entry(anilist_id):
    """The SeaDex entry for an AniList id -> {notes, comparison, incomplete, releases:[...]} or None."""
    def _run():
        qs = urllib.parse.urlencode({"filter": f"(alID={int(anilist_id)})", "expand": "trs", "perPage": 1})
        data = http_pool.http_json("GET", f"https://releases.moe/api/collections/entries/records?{qs}", timeout=20)
        items = data.get("items") or []
        if not items:
            return None
        it = items[0]
        rels = []
        for tr in (it.get("expand") or {}).get("trs") or []:
            files = [f for f in tr.get("files") or [] if str(f.get("name") or "").lower().endswith((".mkv", ".mp4", ".avi", ".m2ts"))]
            url = tr.get("url") or ""
            nyaa = _RE_NYAA.search(url)
            ih = str(tr.get("infoHash") or "").lower()
            rels.append({"group": (tr.get("releaseGroup") or "").strip(), "best": bool(tr.get("isBest")), "dual": bool(tr.get("dualAudio")),
                         "tracker": tr.get("tracker") or "", "nyaa": nyaa.group(1) if nyaa else "",
                         "hash": ih if _re.fullmatch(r"[0-9a-f]{40}", ih) else "",
                         "sizes": sorted(int(f.get("length") or 0) for f in files if f.get("length")),
                         "names": [f.get("name") for f in files][:3], "tags": tr.get("tags") or []})
        return {"notes": (it.get("notes") or "").strip(), "comparison": it.get("comparison") or "",
                "incomplete": bool(it.get("incomplete")), "releases": rels}
    return config.ttl_cached(f"seadex_entry_{int(anilist_id)}", 7 * _DAY, _run)


def _public(rel):
    """A release this setup can download: a public tracker (Nyaa) with a known torrent. AnimeBytes is private."""
    return bool((rel["nyaa"] or rel["hash"]) and rel["tracker"].lower() != "ab" and rel["sizes"])


# ----------------------------------------------------------------------------------------------- library
def _arr_folders():
    """Folder name -> ('sonarr', tvdbId) / ('radarr', imdbId), for folders whose name carries no id tag."""
    def _build():
        out = {}
        if config.ANIME_SONARR_URL:
            for x in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or []:
                if x.get("path") and x.get("tvdbId"):
                    out[x["path"].rstrip("/").rsplit("/", 1)[-1].lower()] = ("sonarr", int(x["tvdbId"]))
        if config.ANIME_RADARR_URL:
            for x in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []:
                if x.get("path") and x.get("imdbId"):
                    out[x["path"].rstrip("/").rsplit("/", 1)[-1].lower()] = ("radarr", x["imdbId"])
        return out
    return config.ttl_cached("seadex_arr_folders", 1800, _build)


def _library(shoko_id):
    """Shoko's files for a series: sizes, dub, Sonarr/Radarr target."""
    data = http_pool.shoko_req("GET", f"/api/v3/Series/{int(shoko_id)}/File?include=MediaInfo&pageSize=1000", timeout=60)
    files = data.get("List", data) if isinstance(data, dict) else (data or [])
    out = {"files": [], "tvdb": None, "imdb": None, "slots": set()}
    for f in files:
        langs = [l for l in f.get("AudioLanguages") or [] if l and l != "None"]
        dual = "English" in langs and any(l != "English" for l in langs)
        rel = ((f.get("Locations") or [{}])[0].get("RelativePath")) or ""
        out["files"].append({"size": int(f.get("Size") or 0), "dual": dual, "known": bool(langs), "path": rel})
        m = _RE_TVDB.search(rel)
        folder = rel.strip("/").split("/", 1)[0].lower()
        arr_id = _arr_folders().get(folder) if not (m or _RE_IMDB.search(rel)) else None
        if arr_id and arr_id[0] == "radarr":
            out["imdb"] = arr_id[1]
        if m or (arr_id and arr_id[0] == "sonarr"):
            out["tvdb"] = int(m.group(1)) if m else arr_id[1]
            s = _RE_SLOT.search(rel.rsplit("/", 1)[-1])
            if s:
                out["slots"].add((int(s.group(1)), int(s.group(2))))
        m = _RE_IMDB.search(rel)
        if m:
            out["imdb"] = m.group(1)
    return out


def _has_dub_already(title, lib):
    """Are the files this release would replace dual audio? (SeaDex's 'Alt' for one NieR:Automata episode went over a dual-audio Blu-ray
    file.) One episode by its slot, a pack by all of them. -> bool"""
    m = _RE_SLOT.search(title or "")
    slot = (int(m.group(1)), int(m.group(2))) if m else None
    hit = []
    for f in lib["files"]:
        s = _RE_SLOT.search(f["path"].rsplit("/", 1)[-1])
        if not slot or (s and (int(s.group(1)), int(s.group(2))) == slot):
            hit.append(f["dual"])
    return bool(hit) and all(hit)


def _held(lib, rel):
    """Share of the library's files that are exactly this release's files (same byte size)."""
    sizes = set(rel["sizes"])
    if not lib["files"] or not sizes:
        return 0.0
    return sum(1 for f in lib["files"] if f["size"] in sizes) / len(lib["files"])


# ---------------------------------------------------------------------------------------------- decision
def _key(rel):
    return (rel["dual"], rel["best"])


def decide(ent, lib, name=""):
    """-> (action, target, why). action: keep | upgrade | skip. Rules first; the LLM reads SeaDex's notes when they
    matter (two equally good picks, or a warning in the notes about the one the rules chose)."""
    if not lib["files"]:
        return "skip", None, "nothing in the library yet (the Release Hunter looks for missing episodes)"
    rels = [r for r in ent["releases"] if r["group"]]
    if not rels:
        return "skip", None, "SeaDex lists no releases"
    lib_dual = sum(f["dual"] for f in lib["files"]) >= 0.8 * len(lib["files"])
    # audio languages Shoko hasn't read: it may well have a dub, so only a dual-audio release may replace it
    lib_unknown = sum(not f["known"] for f in lib["files"]) > 0.2 * len(lib["files"])
    held = sorted(((_held(lib, r), r) for r in rels), key=lambda x: -x[0])
    have = held[0][1] if held and held[0][0] >= 0.5 else None
    usable = [r for r in rels if _public(r)]
    if lib_dual or lib_unknown:
        usable = [r for r in usable if r["dual"]]   # never trade an English dub away
    if not usable:
        why = ("the library copy has an English dub and no downloadable SeaDex release does" if lib_dual
               else "the library's audio languages are unknown and no downloadable SeaDex release has a dub" if lib_unknown
               else "no SeaDex release is on a public tracker")
        return "keep", have, why
    top = max(_key(r) for r in usable)
    picks = [r for r in usable if _key(r) == top]
    # one release per group (the same release is often listed for Nyaa and AnimeBytes)
    seen, uniq = set(), []
    for r in picks:
        if r["group"].lower() not in seen:
            seen.add(r["group"].lower())
            uniq.append(r)
    picks = uniq
    if have and (_key(have) >= top or any(r["group"].lower() == have["group"].lower() for r in picks)):
        return "keep", have, f"already the SeaDex {'Best' if have['best'] else 'Alt'} release ({have['group']}{', dual audio' if have['dual'] else ''})"
    target, why = picks[0], ""
    warn = ent["notes"] and _RE_NOTE_WARN.search(ent["notes"])
    if len(picks) > 1 or warn:
        target, why = _llm_pick(ent, picks, lib, lib_dual, have, name) or (picks[0], "")
        if target is None:
            return "keep", have, why or "the LLM advised keeping the library copy after reading SeaDex's notes"
    label = f"{target['group']} ({'Best' if target['best'] else 'Alt'}{', dual audio' if target['dual'] else ''})"
    now = f"{have['group']} (SeaDex {'Best' if have['best'] else 'Alt'})" if have else ("a dual-audio non-SeaDex release" if lib_dual else "a non-SeaDex release")
    return "upgrade", target, why or f"SeaDex recommends {label}; the library has {now}"


def _llm_pick(ent, picks, lib, lib_dual, have, name):
    """Let the LLM read SeaDex's notes and pick among equally ranked releases. -> (release|None, why) or None."""
    try:
        from . import groups
        opts = "\n".join(f"{i + 1}. {r['group']}: {'Best' if r['best'] else 'Alt'}, {'dual audio' if r['dual'] else 'Japanese audio only'}, "
                         f"{len(r['sizes'])} file(s), {sum(r['sizes']) / 1e9:.1f} GB, tags: {', '.join(r['tags'][:6]) or 'none'}"
                         for i, r in enumerate(picks))
        cur = (f"{have['group']} (a SeaDex {'Best' if have['best'] else 'Alt'} release)" if have else "a release SeaDex doesn't list") + \
              (", with an English dub" if lib_dual else "")
        prompt = (f"Anime: {name}\nThe library currently has {cur}: {len(lib['files'])} file(s), {sum(f['size'] for f in lib['files']) / 1e9:.1f} GB.\n"
                  f"The goal is the best release, with English dual audio whenever one exists.\n"
                  f"SeaDex (the community's best-release guide) lists these candidates, equally ranked by Best/dual audio:\n{opts}\n\n"
                  f"SeaDex notes:\n{ent['notes'][:2500] or '(none)'}\n\n"
                  "Read the notes. Choose the candidate that best meets the goal, or 0 to keep the library copy (only when the notes "
                  "say every candidate is worse, incomplete or broken). Reply JSON: {\"choice\": <number>, \"why\": \"<one sentence>\"}")
        j = groups._chat(prompt, predict=200) or {}
        n = int(j.get("choice"))
        why = str(j.get("why") or "")[:240]
        if n == 0:
            return None, f"LLM: {why}"
        if 1 <= n <= len(picks):
            return picks[n - 1], f"LLM read SeaDex's notes: {why}"
    except Exception as ex:
        print(f"[WARN] SeaDex: LLM pick failed for {name}: {ex}")
    return None


# ------------------------------------------------------------------------------------------------ search
def _find(target, queries):
    """The exact torrent (by info hash or Nyaa id) through Prowlarr, plus a usenet copy with the same title and size."""
    from . import hunter
    for used, q in enumerate(queries, 1):
        res = hunter._prowlarr_search(q)
        exact = [r for r in res if (target["hash"] and str(r.get("infoHash") or "").lower() == target["hash"])
                 or (target["nyaa"] and _RE_NYAA.search(str(r.get("infoUrl") or r.get("guid") or "")) and
                     _RE_NYAA.search(str(r.get("infoUrl") or r.get("guid") or "")).group(1) == target["nyaa"])]
        if exact:
            t = exact[0]
            nzb = [r for r in res if r.get("protocol") == "usenet" and parser.norm_title(r.get("title") or "") == parser.norm_title(t.get("title") or "")
                   and abs(int(r.get("size") or 0) - int(t.get("size") or 0)) <= 0.01 * int(t.get("size") or 1)]
            return t, (nzb[0] if nzb else None), used
    return None, None, len(queries)


def _downloads_free_gb():
    try:
        for d in http_pool.arr_req("sonarr", "GET", "/api/v3/diskspace", timeout=30) or []:
            if str(d.get("path") or "").rstrip("/").endswith("downloads"):
                return int(d.get("freeSpace") or 0) / 1e9
    except Exception:
        pass
    return None


def _arr_item(arr, lib):
    """The Sonarr series / Radarr movie the library files belong to."""
    def _build():
        if arr == "sonarr":
            return {int(x["tvdbId"]): x for x in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60) or [] if x.get("tvdbId")}
        return {x["imdbId"]: x for x in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or [] if x.get("imdbId")}
    return config.ttl_cached(f"seadex_{arr}_items", 1800, _build).get(lib["tvdb"] if arr == "sonarr" else lib["imdb"])


def _profile_verdict(arr, item, target, lib):
    """Before spending a search: would the quality profile take this release at all? -> (ok, why).
    Unmonitored items are never upgraded. When the library copy has the same quality and a custom-format score at
    least as high as the SeaDex release's file name scores, the profile keeps the library copy (TRaSH's tier lists
    don't include every SeaDex muxer), so it is not sent: grabbing past the profile would make Sonarr upgrade back."""
    if not item.get("monitored"):
        return False, "not monitored in " + arr.title()
    if arr == "sonarr":
        efs = [e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(item['id'])}", timeout=60) or []
               if (lambda m: m and (int(m.group(1)), int(m.group(2))) in lib["slots"])(_RE_SLOT.search(str(e.get("relativePath") or "")))]
    else:
        efs = [item["movieFile"]] if item.get("movieFile") else []
    if not efs or not target["names"]:
        return True, ""
    p = http_pool.arr_req(arr, "GET", f"/api/v3/parse?title={urllib.parse.quote(target['names'][0])}", timeout=30) or {}
    score = p.get("customFormatScore")
    qual = (((p.get("parsedEpisodeInfo") or p.get("parsedMovieInfo") or {}).get("quality") or {}).get("quality") or {}).get("name")
    cur_q = {((e.get("quality") or {}).get("quality") or {}).get("name") for e in efs}
    cur_s = min(int(e.get("customFormatScore") or 0) for e in efs)
    if score is not None and cur_q == {qual} and int(score) <= cur_s:
        return False, f"your profile scores the library copy higher ({cur_s} vs {score} for {target['group']}, both {qual})"
    return True, ""


def _maps_ok(arr, rel_title, lib):
    """Sonarr/Radarr must map the release to this show's episodes (or this movie) before it is pushed."""
    p = http_pool.arr_req(arr, "GET", f"/api/v3/parse?title={urllib.parse.quote(rel_title)}", timeout=30) or {}
    if arr == "radarr":
        m = p.get("movie") or {}
        return bool(m and lib["imdb"] and m.get("imdbId") == lib["imdb"]), m.get("title") or "?"
    s = p.get("series") or {}
    if not s or int(s.get("tvdbId") or 0) != int(lib["tvdb"] or 0):
        return False, f"maps to {s.get('title') or 'no series'}"
    eps = {(int(e["seasonNumber"]), int(e["episodeNumber"])) for e in p.get("episodes") or []}
    if not eps:
        return False, "Sonarr can't tell which episodes it holds"
    seasons = {s_ for s_, _ in lib["slots"]}
    if not lib["slots"] or not {s_ for s_, _ in eps} <= seasons or len(eps & lib["slots"]) < 0.5 * min(len(eps), len(lib["slots"])):
        return False, f"Sonarr maps it to {len(eps)} episode(s) that aren't this entry's"
    return True, f"{len(eps)} episode(s)"


# --------------------------------------------------------------------------------------------------- run
def run(dry=None, check=CHECK_PER_RUN, searches=SEARCH_PER_RUN):
    """One pass. -> report dict."""
    _ensure_table()
    dry = config.HUNT_DRY_RUN if dry is None else dry
    from . import hunter
    from .anidata import shoko_list_all
    mappings.MAPPINGS.refresh_if_needed()
    now = int(time.time())
    with db.db_conn() as c:
        seen = {r["anidb_id"]: dict(r) for r in c.execute("SELECT anidb_id, checked_at, pushed_at, status FROM seadex_log")}

    def due(aid):
        r = seen.get(aid)
        if not r:
            return True
        wait = PUSHED_RECHECK_DAYS if r.get("pushed_at") and now - int(r["pushed_at"]) < RECHECK_DAYS * _DAY else RECHECK_DAYS
        return now - int(r.get("checked_at") or 0) >= wait * _DAY
    series = [s for s in shoko_list_all("/api/v3/Series") if (s.get("IDs") or {}).get("AniDB") and due(int(s["IDs"]["AniDB"]))]
    series.sort(key=lambda s: (int((seen.get(int(s["IDs"]["AniDB"])) or {}).get("checked_at") or 0), int(s["IDs"]["AniDB"])))
    rep = {"checked": 0, "no_entry": 0, "keep": 0, "upgrade": 0, "pushed": 0, "not_found": 0, "rejected": 0, "unmapped": 0, "too_big": 0, "profile_keeps": 0,
           "dry": dry, "items": [], "gb": 0.0}
    for s in series[:check]:
        aid, name = int(s["IDs"]["AniDB"]), s.get("Name") or ""
        status, detail, pushed = "", {}, None
        try:
            al = mappings.MAPPINGS.anidb_to_anilist(aid)
            ent = entry(al) if al else None
            rep["checked"] += 1
            if not ent:
                status = "no_entry"
            else:
                lib = _library(s["IDs"]["ID"])
                action, target, why = decide(ent, lib, name)
                detail = {"why": why, "target": target and {k: target[k] for k in ("group", "best", "dual", "nyaa")},
                          "lib_files": len(lib["files"]), "lib_dual": sum(f["dual"] for f in lib["files"])}
                status = action
                if action == "upgrade":
                    arr = "sonarr" if lib["tvdb"] else ("radarr" if lib["imdb"] else None)
                    if not arr:
                        status, detail["why"] = "unmapped", "files aren't in a Sonarr or Radarr folder"
                    elif not _arr_item(arr, lib):
                        status, detail["why"] = "unmapped", f"not found in {arr.title()}"
                    elif not (pv := _profile_verdict(arr, _arr_item(arr, lib), target, lib))[0]:
                        status, detail["why"] = "profile_keeps", f"{detail['why']} — {pv[1]}"
                    elif searches <= 0 or rep["gb"] >= MAX_GB_PER_RUN:
                        status = "upgrade_later"
                    else:
                        names = [n for n in [name] + hunter._main_titles(tvdb_id=lib["tvdb"]) if n] if arr == "sonarr" else [name]
                        queries = hunter._queries([f"{target['group']} {n}" for n in names]) or [f"{target['group']} {name}"]
                        tor, nzb, used = _find(target, queries)
                        searches -= used
                        if not tor:
                            status, detail["why"] = "not_found", f"{detail['why']} — not on your indexers"
                        else:
                            rel = nzb or tor
                            ok_map, note = _maps_ok(arr, rel["title"], lib)
                            detail.update(release=rel["title"], protocol=rel.get("protocol"), gb=round(int(rel.get("size") or 0) / 1e9, 1), mapping=note)
                            gb = int(rel.get("size") or 0) / 1e9
                            free = _downloads_free_gb()
                            if not ok_map:
                                status = "unmapped"
                            elif arr == "sonarr" and not target.get("best") and _has_dub_already(rel["title"], lib):
                                status, detail["why"] = "keep", f"{detail['why']} — only SeaDex's second choice, and what it would replace has both languages already"
                            elif gb > MAX_GB_PER_RELEASE:
                                status, detail["why"] = "too_big", f"{detail['why']} — {gb:.0f} GB is over the {MAX_GB_PER_RELEASE} GB limit, left for you"
                            elif free is not None and free - gb < DOWNLOAD_HEADROOM_GB:
                                status, detail["why"] = "upgrade_later", f"{detail['why']} — waiting for space on the download disk ({free:.0f} GB free)"
                            elif dry:
                                status = "would_push"
                            else:
                                ok, rej, _res = hunter._push(arr, rel, {})
                                if ok:
                                    status, pushed = "pushed", rel["title"]
                                    rep["gb"] += int(rel.get("size") or 0) / 1e9
                                    config.diag_log("SEADEX", f"Sent {rel['title']} to {arr.title()} for '{name}': {detail['why']}")
                                else:
                                    status, detail["rejected"] = "rejected", "; ".join(rej)[:300] if isinstance(rej, list) else str(rej)[:300]
        except Exception as ex:
            status, detail = "error", {"why": str(ex)[:200]}
        key = status if status in rep else ("upgrade" if status in ("would_push", "upgrade_later") else None)
        if key:
            rep[key] += 1
        if status == "pushed":
            rep["upgrade"] += 1
        if status not in ("no_entry", "keep"):
            rep["items"].append({"name": name, "status": status, **detail})
        with db.db_conn() as c:
            c.execute("INSERT INTO seadex_log (anidb_id, name, checked_at, status, detail_json, pushed_title, pushed_at) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(anidb_id) DO UPDATE SET name=excluded.name, checked_at=excluded.checked_at, status=excluded.status, "
                      "detail_json=excluded.detail_json, pushed_title=COALESCE(excluded.pushed_title, seadex_log.pushed_title), "
                      "pushed_at=COALESCE(excluded.pushed_at, seadex_log.pushed_at)",
                      (aid, name, now if status != "upgrade_later" else int((seen.get(aid) or {}).get("checked_at") or 0),
                       status, json.dumps(detail), pushed, now if pushed else None))
    return rep


_ONLY_SCORE = _re.compile(r"^Not (?:a Custom Format|an upgrade)\b|^One or more episodes expected", _re.I)


def score_only(messages, group):
    """Sonarr holds a finished upgrade back for its score alone, because its files don't name their group: '[TTGA] Soredemo
    Ayumu ... [BD Remux]' holds 'S01E01-You Are Cute, Senpai.mkv'. -> bool"""
    msgs = [str(m) for st in messages or [] for m in st.get("messages") or []]
    return bool(group) and any(_ONLY_SCORE.search(m) for m in msgs)   # its openings and menus are refused for reasons of their own


def import_held():
    """An upgrade this module sent, downloaded and held back for its score: imported under its group's name. -> downloads"""
    from . import arrs
    if not config.ANIME_SONARR_URL or config.HUNT_DRY_RUN:
        return 0
    with db.db_conn() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='seadex_log'").fetchone():
            return 0
        sent = {}
        for r in c.execute("SELECT detail_json FROM seadex_log WHERE pushed_at>?", (int(time.time()) - 14 * _DAY,)):
            d = json.loads(r["detail_json"] or "{}")
            if d.get("release") and (d.get("target") or {}).get("group"):
                sent[_re.sub(r"[\W_]+", "", d["release"].lower())] = d["target"]["group"]
    if not sent:
        return 0
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}
    done, seen = 0, set()
    for x in q.get("records") or []:
        dl = x.get("downloadId")
        if not dl or dl in seen or x.get("trackedDownloadState") not in ("importPending", "importBlocked") or not x.get("statusMessages"):
            continue
        seen.add(dl)
        hist = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?pageSize=50&downloadId={dl}&eventType=1", timeout=30) or {}
        names = {_re.sub(r"[\W_]+", "", str(h.get("sourceTitle") or "").lower()) for h in hist.get("records") or []}
        group = next((g for n, g in sent.items() if n in names), None)
        if not score_only(x["statusMessages"], group):
            continue
        want = {int(h["episodeId"]) for h in hist.get("records") or []}
        files = [{"path": m["path"], "seriesId": x["seriesId"], "episodeIds": [int(e["id"]) for e in m["episodes"]], "quality": m["quality"],
                  "languages": m.get("languages") or [], "releaseGroup": group, "downloadId": dl, "indexerFlags": 0}
                 for m in http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={dl}&filterExistingFiles=false", timeout=90) or []
                 if m.get("episodes") and {int(e["id"]) for e in m["episodes"]} <= want
                 and m.get("rejections") and all(_ONLY_SCORE.search(str(r.get("reason"))) for r in m["rejections"])]
        if {i for f in files for i in f["episodeIds"]} != want or len(files) > len(want):
            continue   # not every episode has its one file
        arrs.manual_import("sonarr", files)
        config.diag_log("IMPORT", f"Imported {len(files)} file(s) of the upgrade '{x.get('title')}' as {group}")
        done += 1
    return done


def summary():
    _ensure_table()
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT status, COUNT(*) n FROM seadex_log GROUP BY status")]
        recent = [dict(r) for r in c.execute("SELECT name, status, detail_json, pushed_title FROM seadex_log WHERE status NOT IN ('keep','no_entry') "
                                             "ORDER BY checked_at DESC LIMIT 15")]
    return {"by_status": {r["status"]: r["n"] for r in rows},
            "recent": [{"name": r["name"], "status": r["status"], "why": json.loads(r["detail_json"] or "{}").get("why"),
                        "release": r["pushed_title"] or json.loads(r["detail_json"] or "{}").get("release")} for r in recent]}
