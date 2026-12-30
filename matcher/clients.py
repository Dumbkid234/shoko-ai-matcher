"""Service clients: Shoko v3, slim ArrIndex, Jellyfin VRAM, Ollama, AniList, SearXNG, SeaDex."""
import collections
import json
import shutil
import subprocess
import gc
import os
import re
import threading
import time
import urllib.parse

from . import config, db, http_pool, parser, telemetry


class ScanCache:
    """Thread-safe per-scan memoization cache with hit/miss telemetry & optional cap."""
    def __init__(self, max_entries=0):
        self._lock = threading.Lock()
        self._store = collections.OrderedDict()   # LRU: evict least-recently used, not everything
        self.max_entries = int(max_entries)
        self.hits = {}
        self.misses = {}

    def get_or_set(self, key, fn):
        cat = str(key[0]) if isinstance(key, tuple) and key else "other"
        with self._lock:
            if key in self._store:
                self.hits[cat] = self.hits.get(cat, 0) + 1
                self._store.move_to_end(key)
                return self._store[key]
        val = fn()
        with self._lock:
            if key not in self._store:
                while self.max_entries and len(self._store) >= self.max_entries:
                    self._store.popitem(last=False)
                self.misses[cat] = self.misses.get(cat, 0) + 1
                self._store[key] = val
            return self._store[key]

    def stats(self):
        with self._lock:
            th, tm = sum(self.hits.values()), sum(self.misses.values())
            return {
                "total_hits": th, "total_misses": tm,
                "hit_rate_pct": round(100.0 * th / (th + tm), 1) if (th + tm) else 0.0,
                "hits": dict(self.hits), "misses": dict(self.misses),
            }

    def invalidate_anidb(self, aid):
        aid = int(aid)
        with self._lock:
            self._store.pop(("anidb", aid), None)
            for k in [k for k in self._store if (k[0] == "anidb_eps" and k[1] == aid) or k[0] in ("search", "folder", "tmdb", "related")]:
                self._store.pop(k, None)

    def invalidate_series(self, sid):
        sid = int(sid)
        with self._lock:
            for k in [k for k in self._store if k[0] == "eps" and k[1] == sid]:
                self._store.pop(k, None)

    def mark_episodes_linked(self, sid, eids):
        sid = int(sid)
        eid_set = {int(x) for x in eids}
        with self._lock:
            for k, eps in self._store.items():
                if k[0] == "eps" and k[1] == sid and isinstance(eps, list):
                    for e in eps:
                        if e["episode_id"] in eid_set:
                            e["has_file"] = True


_ARR_LIST_TTL = 120.0


def sonarr_series_list():
    """Full Sonarr series list, shared for 2 min (invalidated by *Arr webhooks and after moves/remaps)."""
    return config.ttl_cached("sonarr_series", _ARR_LIST_TTL, lambda: http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=30) or [])


def radarr_movie_list():
    return config.ttl_cached("radarr_movies", _ARR_LIST_TTL, lambda: http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=30) or [])


_DEFAULT_ORDERS = {"", "default", "aired", "airedorder", "official", "standard", "none", "0"}


def _sonarr_v5_series():
    def _run():
        try:
            lst = http_pool.arr_req("sonarr", "GET", "/api/v5/series", timeout=30) or []
        except Exception:
            return []
        return lst if isinstance(lst, list) else []
    return config.ttl_cached("sonarr_v5_series", 1800.0, _run)


def sonarr_series_orders():
    """{sonarr_series_id: 'dvd'|'absolute'|'alternate'|...} for series not using TVDB's aired ('official') order.
    Sonarr v5 keeps it as the series' seasonType (its seasonTypes list the orders TVDB has); {} on older Sonarr."""
    out = {}
    for s in _sonarr_v5_series():
        v = str(s.get("seasonType") or "").strip().lower()
        if v and v not in _DEFAULT_ORDERS and v != "official":
            out[int(s.get("id") or 0)] = v
    return out


def sonarr_order_info(title=None, series_id=None):
    """The episode orders TVDB offers for a show and the one Sonarr uses:
    {'series_id', 'current', 'available': [{'type', 'name', 'seasons', 'episodes'}]} or None (Sonarr < v5)."""
    for s in _sonarr_v5_series():
        if (series_id and int(s.get("id") or 0) == int(series_id)) or (title and s.get("title") == title):
            return {"series_id": int(s["id"]), "current": str(s.get("seasonType") or "official"),
                    "available": [{"type": t.get("type"), "name": t.get("name"), "seasons": t.get("seasonNumbers"), "episodes": t.get("episodeCount")}
                                  for t in s.get("seasonTypes") or []]}
    return None


def invalidate_arr_lists():
    config.ttl_invalidate("sonarr_series")
    config.ttl_invalidate("radarr_movies")
    config.ttl_invalidate("sonarr_orders")


_jf_auth_fail_until = 0.0
_gpu_peak = {"used_mb": 0, "other_mb": 0, "at": ""}


def gpu_snapshot():
    """Real GPU memory from nvidia-smi (injected by the NVIDIA runtime; the Ollama base image asks for the
    'utility' capability). Ollama's own share comes from /api/ps. None when nvidia-smi isn't available.
    Display + Debug Report only: pausing still uses the Jellyfin transcode estimate, because the measured
    figure includes Ollama's runtime overhead and would make the AI pause/unload/reload in a loop."""
    def _run():
        exe = shutil.which("nvidia-smi")
        if not exe:
            return None
        try:
            out = subprocess.run([exe, "--query-gpu=memory.used,memory.total,utilization.gpu,name", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=5).stdout.strip().splitlines()
            used, total, util, name = [x.strip() for x in out[0].split(",", 3)]
            used, total = int(float(used)), int(float(total))
        except Exception:
            return None
        ollama_mb = 0
        try:
            ps = http_pool.http_json("GET", f"{config.OLLAMA_URL}/api/ps", timeout=3) or {}
            ollama_mb = int(sum(int(m.get("size_vram") or 0) for m in (ps.get("models") or [])) / 1048576)
        except Exception:
            pass
        other = max(0, used - ollama_mb)
        if used > _gpu_peak["used_mb"]:
            _gpu_peak.update(used_mb=used, at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if other > _gpu_peak["other_mb"]:
            _gpu_peak["other_mb"] = other
        return {"name": name, "used_mb": used, "total_mb": total, "util_pct": int(float(util or 0)),
                "ollama_mb": ollama_mb, "other_mb": other, "peak": dict(_gpu_peak)}
    return config.ttl_cached("gpu_snapshot", 10.0, _run)


def check_jellyfin_vram(force=False):
    if not config.JELLYFIN_URL or not config.JELLYFIN_KEY:
        return 0, 0
    if time.time() < _jf_auth_fail_until:
        return 0, 0   # key was rejected recently: don't hammer Jellyfin, retry in a few minutes
    def _fetch():
        global _jf_auth_fail_until
        try:
            # Jellyfin 12 disables the legacy X-Emby-Token header by default; use the current scheme
            sessions = http_pool.http_json("GET", f"{config.JELLYFIN_URL}/Sessions", headers={
                "Authorization": f'MediaBrowser Client="shoko-ai-matcher", Version="{config.VERSION}", Token="{config.JELLYFIN_KEY}"',
            }, timeout=5) or []
            est_mb, vid_trans = 0, 0
            for s in sessions:
                ti = s.get("TranscodingInfo")
                if not ti or ti.get("IsVideoDirect") is True:
                    continue
                vid_trans += 1
                est_mb += 1100 if (ti.get("Width") or 0) > 1920 else 450
            config.set_state(jf_vram_mb=est_mb, jf_transcodes=vid_trans, jf_auth_error=False)
            return est_mb, vid_trans
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                if not config.get_state_snapshot().get("jf_auth_error"):
                    print("[WARN] Jellyfin rejected the API key (401/403): VRAM yielding is OFF until JELLYFIN_API_KEY is fixed")
                    config.diag_log("JELLYFIN", "API key rejected (401/403): VRAM yielding disabled; retrying every 10 min")
                config.set_state(jf_auth_error=True, jf_vram_mb=0, jf_transcodes=0)
                _jf_auth_fail_until = time.time() + 600
            return 0, 0
    if force:
        return _fetch()
    return config.ttl_cached("jf_vram", 5.0, _fetch)


def unload_ollama():
    """Unload whatever Ollama has loaded (the matcher model or the reasoning model)."""
    names = {config.OLLAMA_MODEL}
    try:
        names |= {m.get("name") or m.get("model") for m in (http_pool.http_json("GET", f"{config.OLLAMA_URL}/api/ps", timeout=10) or {}).get("models") or []}
    except Exception:
        pass
    for n in names - {None}:
        try:
            http_pool.http_json("POST", f"{config.OLLAMA_URL}/api/generate", payload={"model": n, "keep_alive": 0}, timeout=15)
        except Exception:
            pass


def mem_available_gb():
    """Host RAM that can be used right now (MemAvailable) and this container's own memory cap, in GB."""
    avail = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) / 1048576
    except Exception:
        pass
    cap = None
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = open(p).read().strip()
            if v.isdigit() and int(v) < 1 << 60:
                cap = int(v) / 1073741824
                v2 = p.endswith("memory.max")
                used_p = "/sys/fs/cgroup/memory.current" if v2 else "/sys/fs/cgroup/memory/memory.usage_in_bytes"
                used = int(open(used_p).read().strip())
                # page cache (the model files Ollama just read) is counted in the cap but the kernel drops it under
                # pressure; only memory that can't be reclaimed (anon, shmem) can push the container to an OOM kill
                try:
                    st = dict(ln.split() for ln in open("/sys/fs/cgroup/memory.stat" if v2 else "/sys/fs/cgroup/memory/memory.stat"))
                    used -= int(st.get("file", st.get("total_cache", 0))) - int(st.get("shmem", st.get("total_shmem", 0)))
                except Exception:
                    pass
                cap -= max(used, 0) / 1073741824
            break
        except Exception:
            continue
    return avail, cap


_installed = {}   # name -> (size_gb, when seen): Ollama answers slowly while it is busy generating


def model_info(name):
    """(installed, size_gb, loaded) for an Ollama model. installed is None when Ollama didn't answer (busy),
    which callers treat as unknown, not as missing."""
    loaded = False
    try:
        ps = (http_pool.http_json("GET", f"{config.OLLAMA_URL}/api/ps", timeout=30) or {}).get("models") or []
        loaded = any((m.get("name") or m.get("model")) in (name, f"{name}:latest") for m in ps)
    except Exception:
        pass
    seen = _installed.get(name)
    if seen and time.time() - seen[1] < 600:
        return True, seen[0], loaded
    try:
        tags = (http_pool.http_json("GET", f"{config.OLLAMA_URL}/api/tags", timeout=30) or {}).get("models") or []
    except Exception:
        return (True, seen[0], loaded) if seen else (None, 0.0, loaded)
    hit = next((m for m in tags if m.get("name") in (name, f"{name}:latest") or m.get("model") == name), None)
    if hit:
        _installed[name] = ((hit.get("size") or 0) / 1073741824, time.time())
    return bool(hit), (hit or {}).get("size", 0) / 1073741824, loaded


def reason_model_ok():
    """Can the reasoning model be used right now without squeezing anything else? -> (ok, why).
    Needs it installed and, unless it is already loaded, MemAvailable >= its size + margin (and room under this
    container's own memory cap). Otherwise the caller falls back to the small model."""
    name = config.REASON_MODEL
    if not name or name == config.OLLAMA_MODEL:
        return False, "no separate reasoning model configured"
    installed, size, loaded = model_info(name)
    if installed is False:
        return False, f"{name} isn't downloaded yet"
    if installed is None:
        return False, "Ollama didn't answer (busy); trying again shortly"
    if loaded:
        return True, "already loaded"
    need = size + config.REASON_RAM_MARGIN_GB
    avail, room = mem_available_gb()
    if avail is not None and avail < need:
        return False, f"only {avail:.1f} GB RAM free; {name} needs about {need:.0f} GB"
    if room is not None and room < size:
        return False, f"the container's memory cap leaves {room:.1f} GB; {name} is {size:.0f} GB"
    return True, f"{avail:.0f} GB RAM free" if avail is not None else "ok"


def cpu_threads():
    """Physical cores this container may use (llama.cpp gains little from hyperthreads)."""
    if config.LLM_NUM_THREAD > 0:
        return config.LLM_NUM_THREAD
    try:
        import os
        return max(1, len(os.sched_getaffinity(0)) // 2)
    except Exception:
        return 4


def pull_model(name, progress=None):
    """Download an Ollama model (streams progress). -> (ok, message)"""
    import json as _json
    import urllib.request
    req = urllib.request.Request(f"{config.OLLAMA_URL}/api/pull", data=_json.dumps({"name": name, "stream": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    last = ""
    with urllib.request.urlopen(req, timeout=7200) as resp:
        for raw in resp:
            try:
                j = _json.loads(raw)
            except Exception:
                continue
            if j.get("error"):
                return False, f"Download of {name} failed: {j['error']}"
            st = j.get("status") or ""
            if j.get("total"):
                st = f"{st} {100 * (j.get('completed') or 0) // j['total']}% of {j['total'] / 1073741824:.1f} GB"
            if st != last and progress:
                progress(f"Downloading {name}: {st}")
            last = st
    return True, f"{name} downloaded"


def wait_for_vram_budget():
    # A separate llama.cpp server (LLM_OPENAI_URL) holds its own small, fixed share of VRAM and keeps it either way:
    # pausing frees nothing, so the matcher only yields while it is falling back to Ollama
    paused_at = None
    while True:
        # asked every time round: the server was gone for a minute on Dec 25, 2026, a film was being transcoded, and the
        # guard waited 3 hours for the film to end, with every hunt and subtitle check behind it
        if config.LLM_OPENAI_URL and time.time() >= http_pool._openai_down["until"]:
            if paused_at is not None:
                config.set_state(paused_vram=False)
                telemetry.record_vram_pause(time.time() - paused_at)
            return
        est_mb, vid_trans = check_jellyfin_vram(force=True)
        if est_mb < config.VRAM_PAUSE_MB:
            config.set_state(paused_vram=False)
            if paused_at is not None:
                telemetry.record_vram_pause(time.time() - paused_at)
            return
        if paused_at is None:
            paused_at = time.time()
        config.set_state(
            paused_vram=True,
            progress=f"Paused — Jellyfin using ~{est_mb} MiB VRAM ({vid_trans} video transcode(s)); GPU yielded",
        )
        unload_ollama()
        time.sleep(20)


def anilist_search(query, mapping_idx=None, cache=None):
    if not query:
        return []
    def _run():
        gql = """query ($search: String) {
          Page(page: 1, perPage: 6) {
            media(search: $search, type: ANIME) {
              id idMal format episodes duration
              startDate { year month day }
              title { romaji english }
            }
          }
        }"""
        out = []
        try:
            res = http_pool.http_json("POST", "https://graphql.anilist.co", payload={"query": gql, "variables": {"search": query}}, timeout=12)
            for m in (((res.get("data") or {}).get("Page") or {}).get("media") or []):
                sd = m.get("startDate") or {}
                sdate = f"{sd['year']:04d}-{sd['month']:02d}-{sd['day']:02d}" if sd.get("year") and sd.get("month") and sd.get("day") else (str(sd.get("year") or "") or None)
                aids = mapping_idx.lookup(anilist_id=m.get("id"), mal_id=m.get("idMal")) if mapping_idx else []
                out.append({
                    "anilist_id": m.get("id"), "mal_id": m.get("idMal"), "anidb_ids": aids,
                    "format": m.get("format"), "episodes": m.get("episodes"), "duration": m.get("duration"),
                    "start_date": sdate,
                    "title_romaji": (m.get("title") or {}).get("romaji"),
                    "title_english": (m.get("title") or {}).get("english"),
                })
        except Exception as e:
            print(f"[WARN] AniList search failed for '{query}': {e}")
        return out
    return cache.get_or_set(("anilist", query.lower().strip()), _run) if cache else _run()


def searxng_search(query, mapping_idx=None, cache=None):
    if not query or not config.SEARXNG_URL:
        return []
    def _run():
        try:
            results = []
            # Named engines first, then SearXNG's defaults if they give nothing usable
            for engines in ([config.SEARXNG_ENGINES] if config.SEARXNG_ENGINES else []) + [""]:
                params = {"q": query, "format": "json", "categories": "general"}
                if engines:
                    params["engines"] = engines
                data = http_pool.http_json("GET", f"{config.SEARXNG_URL}/search?{urllib.parse.urlencode(params)}", timeout=15)
                # some engines return redirect links with no host ('http:///url?...'): useless to the matcher
                results = [r for r in (data.get("results") or []) if urllib.parse.urlparse(r.get("url") or "").netloc]
                if results:
                    break
            if not results:
                print(f"[WARN] SearXNG returned no usable results for '{query[:60]}' (unresponsive: {data.get('unresponsive_engines')})")
            out = []
            for r in results[:5]:
                url = r.get("url") or ""
                snip = (r.get("content") or "")[:220]
                mapped_aids = [int(x) for x in re.findall(r"(?:anidb\.net/(?:anime/|a)|aid=)(\d{3,6})", url + " " + snip)]
                if mapping_idx:
                    for mal_m in re.findall(r"myanimelist\.net/anime/(\d+)", url):
                        mapped_aids.extend(mapping_idx.lookup(mal_id=int(mal_m)))
                    for al_m in re.findall(r"anilist\.co/anime/(\d+)", url):
                        mapped_aids.extend(mapping_idx.lookup(anilist_id=int(al_m)))
                item = {"title": (r.get("title") or "")[:120], "url": url, "snippet": snip}
                if mapped_aids:
                    item["anidb_ids"] = sorted(set(mapped_aids))
                out.append(item)
            return out
        except Exception as e:
            return [{"error": f"SearXNG search failed: {e}"}]
    return cache.get_or_set(("searxng", query.lower().strip()), _run) if cache else _run()


def seadex_lookup(anilist_id, cache=None):
    """Query SeaDex (seadex.moe) for community-recommended release groups for an AniList ID."""
    if not anilist_id:
        return []
    al_id = int(anilist_id)
    def _run():
        try:
            qs = urllib.parse.urlencode({"filter": f"(alID={al_id})", "expand": "trs", "perPage": 1})
            data = http_pool.http_json("GET", f"https://seadex.moe/api/collections/entries/records?{qs}", timeout=8)
            items = data.get("items") or []
            if not items:
                return []
            trs = ((items[0].get("expand") or {}).get("trs") or [])
            out, seen = [], set()
            for tr in trs:
                grp = (tr.get("releaseGroup") or "").strip()
                if not grp or grp.lower() in seen:
                    continue
                seen.add(grp.lower())
                out.append({"group": grp, "best": bool(tr.get("isBest")), "dual_audio": bool(tr.get("dualAudio"))})
            return out[:8]
        except Exception:
            return []
    return cache.get_or_set(("seadex", al_id), _run) if cache else _run()


def get_shoko_files(include_only):
    files, page = [], 1
    while True:
        qs = urllib.parse.urlencode([("include_only", include_only), ("include", "AbsolutePaths"), ("pageSize", 100), ("page", page)])
        data = http_pool.shoko_req("GET", f"/api/v3/File?{qs}")
        batch = data.get("List", []) if isinstance(data, dict) else (data or [])
        if not batch:
            break
        files.extend(batch)
        total = data.get("Total", len(files)) if isinstance(data, dict) else len(files)
        if len(files) >= total or len(batch) < 100:
            break
        page += 1
    return files


def queue_avdump_file(file_id, force=False):
    with db.db_conn() as c:
        row = c.execute("SELECT dumped_at FROM avdump_log WHERE file_id=?", (file_id,)).fetchone()
    if row and not force:
        return False
    http_pool.shoko_req("POST", f"/api/v3/File/{int(file_id)}/AVDump?priority=false&immediate=false")
    now = int(time.time())
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO avdump_log (file_id, dumped_at) VALUES (?, ?)", (file_id, now))
        c.execute("UPDATE proposals SET avdumped_at=CURRENT_TIMESTAMP WHERE file_id=?", (file_id,))
    return True


def manual_rescan_interval_s(age_days):
    if age_days < 3:
        return 12 * 3600
    if age_days < 14:
        return 2 * 86400
    if age_days < 60:
        return 7 * 86400
    return 30 * 86400


def rescan_manual_links(force_all=False, max_per_cycle=40):
    files = get_shoko_files("ManualLinks")
    now = int(time.time())
    with db.db_conn() as c:
        logs = {r["file_id"]: (r["checked_at"], r["first_seen_at"]) for r in c.execute("SELECT file_id, checked_at, first_seen_at FROM manual_rescan_log")}
    queued_rows = []
    for f in files:
        if not force_all and len(queued_rows) >= max_per_cycle:
            break
        fid = int(f["ID"])
        last_chk, first_seen = logs.get(fid, (0, None))
        created_ts = parser.parse_iso_ts(f.get("Created") or f.get("Imported"))
        origin_ts = created_ts or first_seen or now
        age_days = max(0.0, (now - origin_ts) / 86400.0)
        if not force_all and (now - last_chk) < manual_rescan_interval_s(age_days):
            continue
        try:
            http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Rescan?priority=false")
            queued_rows.append((fid, now, first_seen or origin_ts))
        except Exception as e:
            print(f"[WARN] Manual-link rescan failed for File #{fid}: {e}")
    if queued_rows:
        with db.db_conn() as c:
            c.executemany("INSERT OR REPLACE INTO manual_rescan_log (file_id, checked_at, first_seen_at) VALUES (?, ?, ?)", queued_rows)
    return len(files), len(queued_rows), {int(f["ID"]) for f in files}


def _anidb_episode_ids(finfo):
    out = []
    for blk in (finfo.get("SeriesIDs") or []):
        sid = (blk.get("SeriesID") or {}).get("ID")
        for ep in (blk.get("EpisodeIDs") or []):
            if ep.get("ID"):
                out.append((int(sid) if sid else None, int(ep["ID"])))
    return out


def series_name(series_id):
    try:
        return http_pool.shoko_req("GET", f"/api/v3/Series/{int(series_id)}", timeout=10).get("Name") or f"Series #{series_id}"
    except Exception:
        return f"Series #{series_id}"


def _episode_label(series_id, episode_id):
    try:
        for e in shoko_list_episodes(int(series_id)):
            if int(e["episode_id"]) == int(episode_id):
                return f"{e['type']} {e['number']} - {e['title']}".strip(" -")
    except Exception:
        pass
    return f"Episode #{episode_id}"


def compare_with_anidb(fid, finfo):
    """After AniDB recognises a file the app linked, check that AniDB agrees with the app's episode.
    Returns None (agrees / nothing to compare) or a dict describing the correction."""
    with db.db_conn() as c:
        p = c.execute("SELECT * FROM proposals WHERE file_id=?", (int(fid),)).fetchone()
    if not p:
        return None
    ours = set(json.loads(p["episode_ids_json"]) if p["episode_ids_json"] else ([int(p["episode_id"])] if p["episode_id"] else []))
    theirs = _anidb_episode_ids(finfo)
    their_ids = {e for _, e in theirs}
    flag = "anidb_agrees" if (not ours or not their_ids or ours == their_ids) else "anidb_corrected"
    corr = None
    if flag == "anidb_corrected":
        sid, eid = theirs[0]
        new_series = series_name(sid) if sid else ""
        new_lbl = _episode_label(sid, eid) if sid else f"Episode #{eid}"
        corr = {"file_id": int(fid), "rel_path": p["rel_path"], "ours": f"{p['series_name']} | {p['episode_label']}", "anidb": f"{new_series} | {new_lbl}", "source": p["source"]}
        with db.db_conn() as c:
            c.execute("UPDATE proposals SET meta_flag='anidb_corrected', reason=?, updated_at=CURRENT_TIMESTAMP WHERE file_id=?",
                      (f"[AniDB later identified this file as {new_series} | {new_lbl}; this app had linked {p['episode_label']}] " + (p["reason"] or ""), int(fid)))
            # The matcher (and the AI's feedback examples) learn from this like from a user correction
            c.execute("INSERT INTO feedback_log (file_id, action, rel_path, prev_series, prev_episode, prev_conf, prev_source, new_series, new_episode) VALUES (?, 'anidb_corrected', ?, ?, ?, ?, ?, ?, ?)",
                      (int(fid), p["rel_path"], p["series_name"], p["episode_label"], p["confidence"], p["source"], new_series, new_lbl))
        config.diag_log("ANIDB_FIX", f"#{fid} {p['rel_path'][-80:]}: app linked {p['episode_label']}, AniDB says {new_series} | {new_lbl}")
    else:
        with db.db_conn() as c:
            c.execute("UPDATE proposals SET meta_flag=CASE WHEN COALESCE(meta_flag,'') IN ('', 'early_release', 'wrong_metadata', 'user_undone') THEN 'anidb_agrees' ELSE meta_flag END WHERE file_id=?", (int(fid),))
    return corr


def detect_anidb_graduations(manual_id_set, unrec_id_set):
    """Returns the file IDs whose AniDB match disagrees with the app's link (they need an *Arr re-check)."""
    with db.db_conn() as c:
        approved = [int(r["file_id"]) for r in c.execute("SELECT file_id FROM proposals WHERE status='approved'").fetchall()]
        # Files that graduated before v9.0 were never compared: do each of them once
        unchecked = [int(r["file_id"]) for r in c.execute("SELECT file_id FROM proposals WHERE status='anidb_upgraded' AND COALESCE(meta_flag,'') NOT IN ('anidb_agrees','anidb_corrected')").fetchall()]
    graduated_ids, gone_ids, corrected = [], [], []
    for fid in unchecked:
        try:
            finfo = http_pool.shoko_req("GET", f"/api/v3/File/{fid}?include=XRefs", timeout=10)
            if finfo and finfo.get("ID") and compare_with_anidb(fid, finfo):
                corrected.append(fid)
        except Exception:
            pass
    for fid in approved:
        if fid in manual_id_set or fid in unrec_id_set:
            continue
        try:
            finfo = http_pool.shoko_req("GET", f"/api/v3/File/{fid}?include=XRefs", timeout=10)
            if finfo and finfo.get("ID"):
                graduated_ids.append((fid,))
                if compare_with_anidb(fid, finfo):
                    corrected.append(fid)
        except Exception as e:
            if "HTTP 404" in str(e):
                gone_ids.append((fid,))   # deleted/upgraded in Sonarr/Radarr: stop checking it every scan
    if gone_ids:
        with db.db_conn() as c:
            c.executemany("UPDATE proposals SET status='file_gone', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", gone_ids)
        config.diag_log("GRAD", f"{len(gone_ids)} approved file(s) no longer exist in Shoko (deleted or replaced): archived")
    if graduated_ids:
        with db.db_conn() as c:
            c.executemany("UPDATE proposals SET status='anidb_upgraded', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", graduated_ids)
        msg = f"{len(graduated_ids)} manually linked file(s) upgraded to native AniDB hash matches!"
        print(f"[ANIDB-GRADUATED] {msg}")
        config.diag_log("GRAD", msg)
    if corrected:
        print(f"[ANIDB-CORRECTED] AniDB disagreed with {len(corrected)} earlier link(s); re-checking their Sonarr/Radarr slots")
    return corrected


def shoko_by_tmdb(media_type, tmdb_id, cache=None):
    if not tmdb_id:
        return []
    kind = "Movie" if media_type == "movie" else "Show"
    def _run():
        try:
            data = http_pool.shoko_req("GET", f"/api/v3/Tmdb/{kind}/{int(tmdb_id)}/Shoko/Series")
        except Exception:
            return []
        items = data.get("List", []) if isinstance(data, dict) else (data or [])
        return [{"series_id": int((s.get("IDs") or {})["ID"]), "name": s.get("Name") or "", "anidb_id": (s.get("IDs") or {}).get("AniDB")} for s in items if (s.get("IDs") or {}).get("ID")]
    return cache.get_or_set(("tmdb", kind, int(tmdb_id)), _run) if cache else _run()


def shoko_by_anidb(anidb_id, cache=None):
    if not anidb_id:
        return None
    def _run():
        try:
            s = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(anidb_id)}/Series")
            sid = (s.get("IDs") or {}).get("ID")
            if sid:
                return {"series_id": int(sid), "name": s.get("Name") or "", "anidb_id": int(anidb_id)}
        except Exception:
            pass
        return None
    return cache.get_or_set(("anidb", int(anidb_id)), _run) if cache else _run()


def shoko_ensure_anidb_series(anidb_id, cache=None):
    aid = int(anidb_id)
    s = shoko_by_anidb(aid, cache=cache)
    if s:
        return s["series_id"], s["name"]
    for qs in ("cacheOnly=true&createSeriesEntry=true&immediate=true", "force=true&createSeriesEntry=true&immediate=true"):
        try:
            http_pool.shoko_req("POST", f"/api/v3/Series/AniDB/{aid}/Refresh?{qs}", timeout=60)
        except Exception:
            pass
        for _ in range(4):
            s = shoko_by_anidb(aid, cache=None)
            if s:
                if cache:
                    cache.invalidate_anidb(aid)
                return s["series_id"], s["name"]
            time.sleep(1.0)
    raise RuntimeError(f"Shoko could not add AniDB #{aid}: AniDB may have removed it or merged it into another entry (look for it among the "
                       f"specials of the show's other entries)")   # 18032 'Battle Digest' is now a special of 9987 'Initial D: Legend'


def shoko_by_folder(folder, cache=None):
    if not folder:
        return []
    def _run():
        try:
            data = http_pool.shoko_req("GET", f"/api/v3/Series/PathEndsWith/{urllib.parse.quote(folder, safe='')}")
            items = data.get("List", []) if isinstance(data, dict) else (data or [])
            return [{"series_id": int((s.get("IDs") or {})["ID"]), "name": s.get("Name") or "", "anidb_id": (s.get("IDs") or {}).get("AniDB")} for s in items if (s.get("IDs") or {}).get("ID")]
        except Exception:
            return []
    return cache.get_or_set(("folder", folder.lower()), _run) if cache else _run()


def shoko_related_anidb(anidb_id, cache=None):
    if not anidb_id:
        return []
    def _run():
        try:
            data = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{int(anidb_id)}/Related")
            items = data.get("List", []) if isinstance(data, dict) else (data or [])
            return [{"anidb_id": a.get("ID"), "title": a.get("Title") or "", "shoko_id": a.get("ShokoID"), "type": a.get("Type")} for a in items][:60]
        except Exception:
            return []
    return cache.get_or_set(("related", int(anidb_id)), _run) if cache else _run()


def shoko_search_series(query, local_only=True, cache=None):
    if not query:
        return []
    def _run():
        out, seen = [], set()
        if local_only:
            try:
                qs = urllib.parse.urlencode({"query": query, "fuzzy": "true", "pageSize": 10})
                data = http_pool.shoko_req("GET", f"/api/v3/Series/Search?{qs}")
                for s in (data.get("List", []) if isinstance(data, dict) else (data or [])):
                    sid = (s.get("IDs") or {}).get("ID")
                    if sid and int(sid) not in seen:
                        seen.add(int(sid))
                        out.append({"series_id": int(sid), "name": s.get("Name") or "", "anidb_id": (s.get("IDs") or {}).get("AniDB")})
            except Exception:
                pass
        try:
            aqs = urllib.parse.urlencode({"query": query, "fuzzy": "true", "local": "true" if local_only else "false", "includeTitles": "true", "pageSize": 20})
            adata = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/Search?{aqs}")
            for a in (adata.get("List", []) if isinstance(adata, dict) else (adata or [])):
                sid, aid = a.get("ShokoID"), a.get("ID")
                if local_only:
                    if sid and int(sid) not in seen:
                        seen.add(int(sid))
                        out.append({"series_id": int(sid), "name": a.get("Title") or "", "anidb_id": aid})
                else:
                    if aid and int(aid) not in seen:
                        seen.add(int(aid))
                        out.append({"anidb_id": int(aid), "title": a.get("Title") or "", "shoko_id": sid, "type": a.get("Type")})
        except Exception:
            pass
        return out[:15]
    return cache.get_or_set(("search", bool(local_only), query.lower().strip()), _run) if cache else _run()


def _parse_dur_min(dur):
    if isinstance(dur, (int, float)) and dur > 0:
        return round(dur / 60000.0 if dur > 18000 else dur / 60.0, 1)
    if isinstance(dur, str):
        m = re.match(r"^\s*(?:(\d+)\.)?(\d+):(\d+):(\d+)", dur)
        if m:
            days = int(m.group(1) or 0)
            mins = days * 1440 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 60.0
            return round(mins, 1) if mins > 0 else None
        try:
            return _parse_dur_min(float(dur))
        except ValueError:
            return None
    return None


def shoko_list_episodes(series_id, search="", ep_min=None, ep_max=None, ep_type=None, cache=None):
    if ep_type and str(ep_type).lower() == "normal":
        ep_type = "Episode"
    sid = int(series_id)
    def _fetch():
        # 0 = all: with 250, no episode past the 250th of a long show was ever seen (Naruto Shippuden, Bleach, Dragon Ball Z, Pokemon)
        params = [("pageSize", 0), ("includeMissing", "true"), ("includeUnaired", "true"), ("includeFiles", "true"), ("includeDataFrom", "AniDB")]
        if search:
            params.append(("search", search))
            params.append(("fuzzy", "true"))
        if ep_type:
            params.append(("type", ep_type))
        qs = urllib.parse.urlencode(params)
        data = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}/Episode?{qs}")
        items = data.get("List", []) if isinstance(data, dict) else (data or [])
        eps = []
        for e in items:
            eid = (e.get("IDs") or {}).get("ID")
            anidb = e.get("AniDB") or {}
            if not eid:
                continue
            flist = e.get("Files") or []
            eps.append({
                "episode_id": int(eid),
                "type": anidb.get("Type") or "Episode",
                "number": anidb.get("EpisodeNumber"),
                "title": e.get("Name") or anidb.get("Title") or "",
                "air_date": anidb.get("AirDate") or "",
                "duration_min": _parse_dur_min(e.get("Duration") or anidb.get("Duration")),
                "has_file": bool(flist) or (e.get("Size") or 0) > 0,
                "file_count": len(flist),
            })
        return eps

    eps = cache.get_or_set(("eps", sid, ep_type), _fetch) if (cache and not search) else _fetch()
    if ep_min is not None or ep_max is not None:
        return [
            e for e in eps
            if (ep_min is None or e["number"] is None or e["number"] >= int(ep_min))
            and (ep_max is None or e["number"] is None or e["number"] <= int(ep_max))
        ]
    return eps


def shoko_list_anidb_episodes(anidb_id, ep_type=None, cache=None):
    if ep_type and str(ep_type).lower() == "normal":
        ep_type = "Episode"
    aid = int(anidb_id)
    def _run():
        params = [("pageSize", 0), ("includeMissing", "true"), ("includeUnaired", "true")]
        if ep_type:
            params.append(("type", ep_type))
        qs = urllib.parse.urlencode(params)
        try:
            data = http_pool.shoko_req("GET", f"/api/v3/Series/AniDB/{aid}/Episode?{qs}")
            items = data.get("List", []) if isinstance(data, dict) else (data or [])
            return [{"anidb_ep_id": e.get("ID"), "type": e.get("Type") or "Episode", "number": e.get("EpisodeNumber"), "title": e.get("Title") or "", "air_date": e.get("AirDate") or ""} for e in items[:40]]
        except Exception:
            return []
    return cache.get_or_set(("anidb_eps", aid, ep_type), _run) if cache else _run()


def shoko_mediainfo(file_id, cache=None):
    fid = int(file_id)
    def _run():
        try:
            mi = http_pool.shoko_req("GET", f"/api/v3/File/{fid}/MediaInfo")
            gen = mi.get("General") or {}
            vids = mi.get("Video") or []
            v0 = vids[0] if vids else {}
            auds = mi.get("Audio") or []
            subs = mi.get("Text") or []
            alangs = [str(a.get("LanguageCode") or a.get("Language") or "").lower() for a in auds if a.get("LanguageCode") or a.get("Language")]
            slangs = [str(s.get("LanguageCode") or s.get("Language") or "").lower() for s in subs if s.get("LanguageCode") or s.get("Language")]
            dur_g, dur_v = _parse_dur_min(gen.get("Duration") or mi.get("Duration")), _parse_dur_min(v0.get("Duration"))
            try:   # frames / frame rate: what the video really lasts, whatever the container header says
                fc, fr = float(v0.get("FrameCount") or 0), float(v0.get("FrameRate") or 0)
                dur_f = round(fc / fr / 60.0, 1) if fc > 0 and fr > 0 else None
            except Exception:
                dur_f = None
            if not isinstance(dur_v, (int, float)) or dur_v <= 0:
                dur_v = dur_f
            if isinstance(dur_v, (int, float)) and dur_v > 0 and (not isinstance(dur_g, (int, float)) or dur_g > 1.5 * dur_v):
                dur_g = dur_v   # a broken container header (600 min for a 24 min episode): the video stream knows better
            return {
                "duration_min": dur_g,
                "width": v0.get("Width"), "height": v0.get("Height"),
                "audio_count": len(auds), "audio_langs": sorted(set(alangs))[:6],
                "sub_langs": sorted(set(slangs))[:6],
                "title": gen.get("Title"),
            }
        except Exception as e:
            return {"error": str(e)}
    return cache.get_or_set(("mi", fid), _run) if cache else _run()


class ArrIndex:
    """Memory-slim Sonarr & Radarr index with lazy per-series episode/history lookup & scored slot matching."""
    def __init__(self, load_history=True):
        self.load_history = load_history
        self._ep_lock = threading.Lock()
        self.sonarr_by_folder, self.sonarr_by_tvdb = {}, {}
        self.sonarr_ep_cache = collections.OrderedDict()   # LRU per Sonarr series
        self.radarr_by_file, self.radarr_by_folder, self.radarr_by_imdb, self.radarr_by_tmdb = {}, {}, {}, {}
        self.radarr_hist_cache = {}
        self._load()

    def _load(self):
        if config.ANIME_SONARR_URL and config.ANIME_SONARR_KEY:
            try:
                raw_s = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=30) or []
                for s in raw_s:
                    slim = {
                        "id": s.get("id"), "title": s.get("title"), "year": s.get("year"),
                        "tvdbId": s.get("tvdbId"), "tmdbId": s.get("tmdbId"), "imdbId": s.get("imdbId"), "runtime": s.get("runtime"),
                        "alt_titles": [t.get("title") for t in (s.get("alternateTitles") or [])[:5] if t.get("title")],
                    }
                    folder = os.path.basename((s.get("path") or "").rstrip("/\\")).lower()
                    if folder:
                        self.sonarr_by_folder[folder] = slim
                    if slim["tvdbId"]:
                        self.sonarr_by_tvdb[int(slim["tvdbId"])] = slim
                del raw_s
            except Exception as e:
                print(f"[WARN] Sonarr load failed: {e}")
        if config.ANIME_RADARR_URL and config.ANIME_RADARR_KEY:
            try:
                raw_m = http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=30) or []
                for m in raw_m:
                    mf = m.get("movieFile") or {}
                    slim_mf = {
                        "id": mf.get("id"), "relativePath": mf.get("relativePath"),
                        "originalFilePath": mf.get("originalFilePath"), "sceneName": mf.get("sceneName"),
                        "releaseGroup": mf.get("releaseGroup"),
                    } if mf else {}
                    alts = [m.get("originalTitle")] + [t.get("title") for t in (m.get("alternateTitles") or [])[:5]]
                    slim = {
                        "id": m.get("id"), "title": m.get("title"), "year": m.get("year"),
                        "tmdbId": m.get("tmdbId"), "imdbId": m.get("imdbId"), "runtime": m.get("runtime"),
                        "alt_titles": [a for a in alts if a and a != m.get("title")],
                        "movieFile": slim_mf,
                    }
                    rp = (slim_mf.get("relativePath") or "").replace("\\", "/")
                    if rp:
                        self.radarr_by_file[os.path.basename(rp).lower()] = slim
                    folder = os.path.basename((m.get("path") or "").rstrip("/\\")).lower()
                    if folder:
                        self.radarr_by_folder[folder] = slim
                    if slim["imdbId"]:
                        self.radarr_by_imdb[str(slim["imdbId"]).lower()] = slim
                    if slim["tmdbId"]:
                        self.radarr_by_tmdb[int(slim["tmdbId"])] = slim
                del raw_m
            except Exception as e:
                print(f"[WARN] Radarr load failed: {e}")
        gc.collect()

    @staticmethod
    def _index_history(hraw):
        recs = hraw.get("records", []) if isinstance(hraw, dict) else (hraw or [])
        recs.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
        by_fid, by_imp, by_dl_grab, by_ep_grab = {}, {}, {}, {}
        latest_imp = None
        for r in recs:
            ev = str(r.get("eventType") or "").lower()
            data = r.get("data") or {}
            if not isinstance(data, dict):
                data = {}
            src_t = r.get("sourceTitle") or ""
            dl_id = r.get("downloadId") or ""
            if ev in ("grabbed", "1") and src_t:
                if dl_id and dl_id not in by_dl_grab:
                    by_dl_grab[dl_id] = src_t
                ep_id = r.get("episodeId")
                if ep_id and ep_id not in by_ep_grab:
                    by_ep_grab[ep_id] = src_t
            elif ev in ("downloadfolderimported", "3"):
                slim_r = {"sourceTitle": src_t, "downloadId": dl_id, "droppedPath": data.get("droppedPath") or ""}
                if latest_imp is None:
                    latest_imp = slim_r
                fid_str = str(data.get("fileId") or "")
                if fid_str and fid_str not in by_fid:
                    by_fid[fid_str] = slim_r
                imp_bn = os.path.basename(str(data.get("importedPath") or "").replace("\\", "/")).lower()
                if imp_bn and imp_bn not in by_imp:
                    by_imp[imp_bn] = slim_r
        return {"by_fid": by_fid, "by_imp": by_imp, "by_dl_grab": by_dl_grab, "by_ep_grab": by_ep_grab, "latest_imp": latest_imp}

    @staticmethod
    def _tail_path(p):
        parts = [x for x in str(p or "").replace("\\", "/").split("/") if x]
        return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "")

    def _get_radarr_source(self, movie, fl):
        mf = movie.get("movieFile") or {}
        orig_path = mf.get("originalFilePath") or ""
        scene_name = mf.get("sceneName") or ""
        rel_group = mf.get("releaseGroup") or ""
        torrent_name = ""
        mid = movie.get("id")
        if self.load_history and mid and config.ANIME_RADARR_URL and config.ANIME_RADARR_KEY:
            if mid not in self.radarr_hist_cache:
                try:
                    hraw = http_pool.arr_req("radarr", "GET", f"/api/v3/history/movie?movieId={mid}", timeout=15)
                    self.radarr_hist_cache[mid] = self._index_history(hraw)
                except Exception as e:
                    print(f"[WARN] Radarr history load failed for {mid}: {e}")
                    self.radarr_hist_cache[mid] = {}
            hidx = self.radarr_hist_cache[mid]
            if hidx:
                mf_id = str(mf.get("id") or "")
                hrec = hidx["by_fid"].get(mf_id) or hidx["by_imp"].get(fl) or hidx.get("latest_imp")
                if hrec:
                    torrent_name = hrec.get("sourceTitle") or hidx["by_dl_grab"].get(hrec.get("downloadId") or "", "")
                    if not orig_path:
                        orig_path = self._tail_path(hrec.get("droppedPath"))
                if not torrent_name and hidx["by_dl_grab"]:
                    torrent_name = next(iter(hidx["by_dl_grab"].values()), "")
        return orig_path, scene_name, torrent_name, rel_group, mf.get("id")

    def find_matching_sonarr_slot(self, sonarr_sid, shoko_ep, expected_tvdb_slots=None):
        """Score all Sonarr slots to find the exact episode match (AniBridge coords + date + title + ep num)."""
        with self._ep_lock:
            entry = self.sonarr_ep_cache.get(sonarr_sid)
        if not entry or not shoko_ep:
            return None
        exp_set = set(expected_tvdb_slots or [])
        s_title = shoko_ep.get("title") or ""
        s_dt = parser.parse_date(shoko_ep.get("air_date"))
        s_num = shoko_ep.get("number")
        is_sp = str(shoko_ep.get("type") or "").lower() != "episode"
        best_ep, best_score = None, 59
        for ep in entry.get("all_eps") or []:
            sc = 0
            slot = (int(ep.get("seasonNumber") or 0), int(ep.get("episodeNumber") or 0))
            if slot in exp_set:
                sc += 140
            ep_dt = parser.parse_date(ep.get("airDate"))
            if s_dt and ep_dt:
                gap = abs((ep_dt - s_dt).days)
                if gap <= 2:
                    sc += 100
                elif gap <= 8:
                    sc += 55
                elif gap <= 35:
                    sc += 20
                elif gap > 180:
                    sc -= 60
            ep_t = ep.get("title") or ""
            if parser.norm_title(ep_t) and parser.norm_title(ep_t) == parser.norm_title(s_title):
                sc += 60
            elif parser.titles_genuinely_match(ep_t, s_title):
                sc += 35
            if s_num is not None and s_num in (ep.get("episodeNumber"), ep.get("absoluteEpisodeNumber"), ep.get("sceneEpisodeNumber")):
                sc += 25
            if is_sp == (slot[0] == 0):
                sc += 10
            if sc > best_score:
                best_score, best_ep = sc, ep
        return best_ep

    def lookup(self, rel_path, filename, path_ids):
        fl = filename.lower()
        parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
        m = (
            self.radarr_by_file.get(fl)
            or (self.radarr_by_imdb.get(path_ids["imdb_id"]) if "imdb_id" in path_ids else None)
            or (self.radarr_by_tmdb.get(path_ids["tmdb_id"]) if "tmdb_id" in path_ids else None)
        )
        if not m:
            for p in parts[:-1]:
                if p.lower() in self.radarr_by_folder:
                    m = self.radarr_by_folder[p.lower()]
                    break
        if m:
            orig_path, scene_name, torrent_name, rel_group, mf_id = self._get_radarr_source(m, fl)
            return {
                "arr": "radarr", "media_type": "movie", "title": m.get("title"),
                "alt_titles": m.get("alt_titles") or [],
                "year": m.get("year"), "tmdb_id": m.get("tmdbId"), "imdb_id": m.get("imdbId"), "runtime": m.get("runtime"),
                "arr_file_id": mf_id,
                "original_file_path": orig_path or None, "scene_name": scene_name or None,
                "torrent_name": torrent_name or None, "release_group": rel_group or None,
            }

        series = self.sonarr_by_tvdb.get(path_ids["tvdb_id"]) if "tvdb_id" in path_ids else None
        if not series:
            for p in parts[:-1]:
                if p.lower() in self.sonarr_by_folder:
                    series = self.sonarr_by_folder[p.lower()]
                    break
        if not series:
            return {"arr": "path_tags", "media_type": "movie" if "imdb_id" in path_ids and "tvdb_id" not in path_ids else "show", **path_ids} if path_ids else None

        sid = series["id"]
        with self._ep_lock:
            cache_entry = self.sonarr_ep_cache.get(sid)
            if cache_entry is not None:
                self.sonarr_ep_cache.move_to_end(sid)
        if cache_entry is None:
            try:
                efiles = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=20) or []
                raw_eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=20) or []
                eps = [
                    {
                        "id": e.get("id"), "episodeFileId": e.get("episodeFileId"),
                        "seasonNumber": e.get("seasonNumber"), "episodeNumber": e.get("episodeNumber"),
                        "absoluteEpisodeNumber": e.get("absoluteEpisodeNumber"),
                        "sceneSeasonNumber": e.get("sceneSeasonNumber"),
                        "sceneEpisodeNumber": e.get("sceneEpisodeNumber"),
                        "sceneAbsoluteEpisodeNumber": e.get("sceneAbsoluteEpisodeNumber"),
                        "title": e.get("title"), "airDate": e.get("airDate"),
                    }
                    for e in raw_eps
                ]
                del raw_eps
                hidx = {}
                if self.load_history:
                    try:
                        hraw = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={sid}", timeout=15)
                        hidx = self._index_history(hraw)
                    except Exception as he:
                        print(f"[WARN] Sonarr history load failed for {sid}: {he}")
                by_efid = {}
                for ep in eps:
                    efid = ep.get("episodeFileId")
                    if efid:
                        by_efid.setdefault(efid, []).append(ep)
                fname_map, ef_by_file, ef_by_id = {}, {}, {}
                for ef in efiles:
                    slim_ef = {
                        "id": ef.get("id"), "originalFilePath": ef.get("originalFilePath"),
                        "sceneName": ef.get("sceneName"), "releaseGroup": ef.get("releaseGroup"),
                    }
                    ef_by_id[ef["id"]] = slim_ef
                    bn = os.path.basename((ef.get("relativePath") or "").replace("\\", "/")).lower()
                    if bn:
                        fname_map[bn] = by_efid.get(ef["id"], [])
                        ef_by_file[bn] = slim_ef
                cache_entry = {"by_file": fname_map, "ef_by_file": ef_by_file, "ef_by_id": ef_by_id, "all_eps": eps, "hist": hidx}
                with self._ep_lock:
                    while not self.load_history and len(self.sonarr_ep_cache) >= 800:
                        self.sonarr_ep_cache.popitem(last=False)
                    self.sonarr_ep_cache[sid] = cache_entry
            except Exception as e:
                print(f"[WARN] Sonarr episode load failed for {sid}: {e}")
                cache_entry = {"by_file": {}, "ef_by_file": {}, "ef_by_id": {}, "all_eps": [], "hist": {}}
                with self._ep_lock:
                    self.sonarr_ep_cache[sid] = cache_entry
        matched_eps = cache_entry["by_file"].get(fl, [])
        matched_ef = cache_entry["ef_by_file"].get(fl)
        if not matched_eps:
            s_num, e_num, a_num = parser.extract_ep_hint(filename)
            for ep in cache_entry["all_eps"]:
                if s_num is not None and e_num is not None and ep.get("seasonNumber") == s_num and ep.get("episodeNumber") == e_num:
                    matched_eps.append(ep)
                elif a_num is not None and ep.get("absoluteEpisodeNumber") == a_num:
                    matched_eps.append(ep)
        if not matched_ef and matched_eps and matched_eps[0].get("episodeFileId"):
            matched_ef = cache_entry["ef_by_id"].get(matched_eps[0]["episodeFileId"])

        orig_path = (matched_ef or {}).get("originalFilePath") or ""
        scene_name = (matched_ef or {}).get("sceneName") or ""
        rel_group = (matched_ef or {}).get("releaseGroup") or ""
        torrent_name = ""
        hidx = cache_entry.get("hist") or {}
        from . import origin as _origin
        known = _origin.get("sonarr", (matched_ef or {}).get("id"))
        if known:
            # moved by the matcher: Sonarr lost this file's origin and its history points at the slot's old file
            orig_path = orig_path or self._tail_path(known.get("dropped_path")) or known.get("original_file_path") or ""
            scene_name = scene_name or known.get("scene_name") or ""
            rel_group = rel_group or known.get("release_group") or ""
            torrent_name = known.get("source_title") or ""
            hidx = {}
        if hidx:
            ef_id = str((matched_ef or {}).get("id") or "")
            hrec = (hidx["by_fid"].get(ef_id) if ef_id else None) or hidx["by_imp"].get(fl)
            if hrec:
                torrent_name = hrec.get("sourceTitle") or hidx["by_dl_grab"].get(hrec.get("downloadId") or "", "")
                if not orig_path:
                    orig_path = self._tail_path(hrec.get("droppedPath"))
            if not torrent_name and matched_eps:
                torrent_name = hidx["by_ep_grab"].get(matched_eps[0].get("id"), "")

        ep_summaries = [
            {
                "season": e.get("seasonNumber"), "episode": e.get("episodeNumber"),
                "absolute": e.get("absoluteEpisodeNumber"),
                "scene_season": e.get("sceneSeasonNumber"), "scene_episode": e.get("sceneEpisodeNumber"),
                "scene_absolute": e.get("sceneAbsoluteEpisodeNumber"),
                "title": e.get("title"), "air_date": e.get("airDate"),
            }
            for e in matched_eps[:4]
        ]
        return {
            "arr": "sonarr", "media_type": "show", "sonarr_series_id": sid,
            "title": series.get("title"), "alt_titles": series.get("alt_titles") or [],
            "year": series.get("year"), "runtime": series.get("runtime"),
            # other specials of the very same day: then the day alone doesn't say which one it is
            "same_day": sum(1 for x in cache_entry["all_eps"] if x.get("seasonNumber") == 0 and x.get("airDate") and matched_eps and x.get("airDate") == matched_eps[0].get("airDate")) - 1
                        if matched_eps and matched_eps[0].get("seasonNumber") == 0 else None,
            "tvdb_id": series.get("tvdbId") or path_ids.get("tvdb_id"),
            "tmdb_id": series.get("tmdbId") or path_ids.get("tmdb_id"),
            "imdb_id": series.get("imdbId") or path_ids.get("imdb_id"),
            "episodes": ep_summaries,
            "arr_file_id": (matched_ef or {}).get("id"),
            "original_file_path": orig_path or None,
            "scene_name": scene_name or None,
            "torrent_name": torrent_name or None,
            "release_group": rel_group or None,
        }
