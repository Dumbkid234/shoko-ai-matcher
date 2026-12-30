"""HTTP Server & REST API routes for Shoko AI Matcher."""
import hashlib
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import llm_agent, audit, clients, config, db, engine, http_pool, jobs, mappings, signalr, telemetry, ui, verify, groups, posters, nsfw

# Header the Web UI sends on every POST. Browsers won't let another website add it to a
# cross-site request, so actions (deletes, remaps) can't be triggered from other pages.
UI_HEADER = "X-Requested-With"
UI_HEADER_VALUE = "shoko-ai-matcher"


def _get_avdump_info():
    def _fetch():
        try:
            avs = http_pool.shoko_req("GET", "/api/v3/AVDump/Status", timeout=4)
            return f"{'Installed' if avs.get('Installed') else 'Not Installed'} (active={len(avs.get('Sessions') or [])})"
        except Exception:
            return "unknown"
    return config.ttl_cached("avdump_status", 60.0, _fetch)


def _manual_link_rows():
    def _fetch():
        rows = []
        for f in clients.get_shoko_files("ManualLinks"):
            fid = int(f["ID"])
            locs = f.get("Locations") or []
            rp = (locs[0].get("RelativePath") or locs[0].get("AbsolutePath") or f"File#{fid}") if locs else f"File#{fid}"
            rows.append({"file_id": fid, "rel_path": rp})
        return rows
    return config.ttl_cached("manual_links", 60.0, _fetch)


def get_api_state(tab="pending", since_sig=""):
    clients.check_jellyfin_vram()
    with db.db_conn() as c:
        counts = dict(c.execute("SELECT status, count(*) FROM proposals GROUP BY status").fetchall())
        flagged_cnt = c.execute("SELECT count(*) FROM proposals WHERE status='pending' AND COALESCE(meta_flag,'') != ''").fetchone()[0]
        audit_open_cnt = c.execute("SELECT count(*) FROM arr_audits WHERE status='open'").fetchone()[0]
        ov_cnt = c.execute("SELECT count(*) FROM overrides").fetchone()[0]
        rows, ai_tasks_map, remap_hist = [], {}, []
        if tab in ("pending", "approved", "ignored", "anidb_upgraded"):
            rows = [dict(r) for r in c.execute("SELECT * FROM proposals WHERE status=? ORDER BY COALESCE(series_name,'zzz'), confidence DESC, filename", (tab,)).fetchall()]
        elif tab == "audit":
            remap_hist = db.list_remap_history(10)
            for t in c.execute("SELECT * FROM ai_tasks WHERE status='proposed'"):
                ai_tasks_map[t["task_key"]] = dict(t)
            rows = [dict(r) for r in c.execute("""
                SELECT * FROM arr_audits
                WHERE status IN ('open', 'blocklisted', 'deleted', 'alt_order', 'remapped', 'rescued')
                ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,
                         CASE severity WHEN 'blatant' THEN 0 ELSE 1 END,
                         updated_at DESC
                LIMIT 2000
            """).fetchall()]
        elif tab == "overrides":
            rows = [dict(r) for r in c.execute("SELECT * FROM overrides ORDER BY id DESC").fetchall()]
    if tab == "groups":
        rows = [{k: v for k, v in r.items() if k != "detail_json"} for r in groups.fix_rows()]
    if tab == "posters":
        rows = posters.rows()
    if tab == "nsfw":
        rows = nsfw.rows()

    if tab == "manual":
        try:
            rows = list(_manual_link_rows())
        except Exception as e:
            rows = [{"file_id": 0, "rel_path": f"Error loading manual links: {e}"}]

    # Only send the (potentially 2000-row) table when it changed since the client's last copy
    sig = hashlib.sha1(json.dumps([tab, rows, ai_tasks_map, remap_hist], sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    unchanged = bool(since_sig) and since_sig == sig

    return {
        "version": config.VERSION, "model": config.OLLAMA_MODEL, "vram_limit_mb": config.VRAM_PAUSE_MB, "gpu": clients.gpu_snapshot(), "verify_summary": verify.last_result().get("summary"), "verify_at": verify.last_result().get("ran_at"), "groups_summary": groups.last_result().get("summary"), "posters_summary": posters.last_result().get("summary"), "nsfw_summary": nsfw.last_result().get("summary"),
        "anibridge_edges": mappings.MAPPINGS.anibridge_edges,
        "state": config.get_state_snapshot(), "avdump": _get_avdump_info(),
        "settings": {
            "ai_auto_sure": db.get_setting("ai_auto_sure", "false").lower() == "true",
            "auto_approve_tier1": db.get_setting("auto_approve_tier1", "true").lower() == "true",
            "auto_blocklist_arr": db.get_setting("auto_blocklist_arr", "false").lower() == "true",
            "auto_sort_groups": db.get_setting("auto_sort_groups", "false").lower() == "true",
            "hunt_auto": db.get_setting("hunt_auto", "false").lower() == "true",
            "hunt_fallback": db.get_setting("hunt_fallback", "true").lower() == "true",
            "specials_auto": db.get_setting("specials_auto", "false").lower() == "true",
            "seadex_auto": db.get_setting("seadex_auto", "true").lower() == "true",
            "guard_auto": db.get_setting("guard_auto", "false").lower() == "true",
            "group_preferences": groups.preferences(),
            "group_big_model": groups.big_model_wanted(),
            **{k: db.get_setting(k, "true").lower() != "false" for k in ("group_rule_spinoffs", "group_rule_remakes", "group_rule_crossovers", "group_rule_universe", "group_learn_pin",
                                                                        "poster_auto", "poster_jf_refresh")},
        },
        "counts": {
            "pending": counts.get("pending", 0), "approved": counts.get("approved", 0),
            "anidb_upgraded": counts.get("anidb_upgraded", 0), "ignored": counts.get("ignored", 0),
            "flagged": flagged_cnt, "audit": audit_open_cnt, "overrides": ov_cnt,
        },
        "tab": tab, "sig": sig, "rows_unchanged": unchanged,
        "rows": None if unchanged else rows,
        "ai_tasks": None if unchanged else ai_tasks_map,
        "remap_history": None if unchanged else remap_hist,
        "jobs": jobs.snapshot(),
    }


def run_health_check():
    checks = []
    def _probe(name, fn):
        t0 = time.monotonic()
        try:
            detail = fn()
            checks.append({"name": name, "ok": True, "ms": round((time.monotonic() - t0) * 1000), "detail": str(detail)})
        except Exception as e:
            checks.append({"name": name, "ok": False, "ms": round((time.monotonic() - t0) * 1000), "detail": str(e)[:180]})

    _probe("Shoko Server", lambda: f"v{http_pool.shoko_req('GET', '/api/v3/Init/Version', timeout=5).get('Server', {}).get('Version', '?')} (SignalR={'Live' if config.get_state_snapshot().get('signalr_connected') else 'Offline'})")
    if config.ANIME_SONARR_URL:
        _probe("Sonarr", lambda: f"v{http_pool.arr_req('sonarr', 'GET', '/api/v3/system/status', timeout=5).get('version', '?')}")
    if config.ANIME_RADARR_URL:
        _probe("Radarr", lambda: f"v{http_pool.arr_req('radarr', 'GET', '/api/v3/system/status', timeout=5).get('version', '?')}")
    _probe("Ollama LLM", lambda: (lambda d: f"{config.OLLAMA_MODEL} ({'installed' if any(m.get('name','').startswith(config.OLLAMA_MODEL) for m in (d.get('models') or [])) else 'NOT FOUND!'})")(http_pool.http_json("GET", f"{config.OLLAMA_URL}/api/tags", timeout=5)))
    if config.JELLYFIN_URL and config.JELLYFIN_KEY:
        _probe("Jellyfin", lambda: f"Connected (VRAM ~{clients.check_jellyfin_vram(force=True)[0]} MiB)")
    if config.SEARXNG_URL:
        _probe("SearXNG", lambda: f"OK ({len(http_pool.http_json('GET', f'{config.SEARXNG_URL}/search?q=anime&format=json', timeout=6).get('results') or [])} results)")
    _probe("SeaDex", lambda: f"OK ({len(http_pool.http_json('GET', 'https://seadex.moe/api/collections/entries/records?perPage=1', timeout=6).get('items') or [])} record)")

    mounts = {}
    for mp in ["/data"] + config.MEDIA_PATHS:
        mounts[mp] = {"exists": os.path.isdir(mp), "writable": os.access(mp, os.W_OK) if os.path.isdir(mp) else False}
    rss_mb = None
    try:
        for ln in open("/proc/self/status", "r"):
            if ln.startswith("VmRSS:"):
                rss_mb = round(int(ln.split()[1]) / 1024.0, 1)
                break
    except Exception:
        pass
    ab_age_h = round((time.time() - os.path.getmtime(config.ANIBRIDGE_PATH)) / 3600.0, 1) if os.path.exists(config.ANIBRIDGE_PATH) else None
    return {
        "version": config.VERSION, "checks": checks, "mounts": mounts,
        "rss_mb": rss_mb, "db_mb": round(os.path.getsize(config.DB_PATH) / (1024 * 1024), 2) if os.path.exists(config.DB_PATH) else 0,
        "anibridge_edges": mappings.MAPPINGS.anibridge_edges, "anibridge_age_h": ab_age_h,
    }


_GUARD_LAST = 0.0


def _watch_queues():
    fl, bl, st = audit.scan_arr_queues()
    telemetry.bump("queue_watch_runs")
    telemetry.bump("queue_watch_flagged", fl)
    telemetry.bump("queue_watch_auto_blocklisted", bl)
    telemetry.bump("queue_watch_stuck", st)
    if fl or bl or st:
        config.diag_log("QUEUE_WATCH", f"2m watcher: {fl} bad grab(s), {bl} auto-blocklisted, {st} stuck")


def _start_hunt_if_due():
    """The Release Hunter starts when it is due, not only on the 6-hour scan tick (a restart pushed that tick back, so
    missing episodes waited up to 12 h)."""
    from . import hunter
    if (db.get_setting("hunt_auto", "false").lower() == "true" and config.PROWLARR_URL
            and time.time() - int(db.get_setting("hunt_last_run", "0") or 0) >= hunter.MIN_HOURS_BETWEEN_RUNS * 3600
            and (jobs._running or {}).get("key") != "hunt"):
        jobs.submit("hunt", "Release Hunter: missing episodes & movies", hunter.run)


def _start_guard_if_due():
    """Open Arr Guard findings get the automatic fixes within the hour, not at the next 6-hour scan (Saint Seiya's two
    misplaced episodes waited hours for a remap the guard was sure of)."""
    global _GUARD_LAST
    if db.get_setting("guard_auto", "false").lower() != "true" or time.time() - _GUARD_LAST < 3600:
        return
    with db.db_conn() as c:
        has_open = c.execute("SELECT 1 FROM arr_audits WHERE status='open' LIMIT 1").fetchone()
    if has_open:
        _GUARD_LAST = time.time()
        jobs.submit("guard_auto", "Arr Guard: automatic safe fixes", audit.auto_guard)


def queue_watcher_loop():
    """Lightweight 2-minute watcher for stuck Manual Import downloads & missed bad grabs."""
    time.sleep(35)
    while True:
        try:
            # Only Arr Guard's own jobs (remaps, deletes) conflict with queue fixes; a library scan (which can spend
            # many minutes in the AI) doesn't, so stuck downloads aren't left waiting behind it
            if config.audit_lock.locked():
                telemetry.bump("queue_watch_skipped_busy")
            else:
                from . import hunter, ova, rawswap, seadex_upgrade, subcheck

                def _profiles_back():   # a show left on the helper profile by a restart; never while a hunt is sending
                    if db.get_setting("film_profile_restore", "{}") not in ("", "{}") and not jobs.is_pending_or_running("hunt"):
                        hunter.restore_film_profiles()
                    if db.get_setting("profile_restore", "{}") not in ("", "{}") and not jobs.is_pending_or_running("hunt"):
                        hunter.restore_profiles()
                # each step on its own: one that keeps failing (Radarr down, one odd queue entry) used to stop every
                # step after it, the Release Hunter and the Arr Guard included, for as long as it lasted
                for step in (_watch_queues, _profiles_back, rawswap.step, ova.import_grabs, ova.drop_extras, seadex_upgrade.import_held, hunter.fix_blocked_imports, hunter.import_blocked_regular, hunter.fix_renumbered_packs, hunter.fix_blocked_radarr,
                             hunter.clean_stale_blocked, hunter.decide_stalled_queue, hunter.import_orphaned, _start_hunt_if_due,
                             engine.sweep_pending_tier1, _start_guard_if_due, subcheck.start_if_due):
                    try:
                        step()
                    except Exception as e:
                        telemetry.record_error(f"queue_watcher:{step.__name__}", e)
                        print(f"[WARN] Queue watcher, {step.__name__}: {telemetry.redact(e)}")
        except Exception as e:
            telemetry.record_error("queue_watcher", e)
            print(f"[WARN] Queue watcher error: {e}")
        time.sleep(120)


_STATIC = {"/logo.svg": ("logo.svg", "image/svg+xml"), "/icon.png": ("icon.png", "image/png"),
           "/favicon.ico": ("icon.png", "image/png"), "/apple-touch-icon.png": ("icon.png", "image/png")}

class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):   # the page was closed before the answer was out
            self.close_connection = True

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/state":
            tab = (qs.get("tab") or ["pending"])[0]
            if tab not in ("pending", "audit", "overrides", "approved", "anidb_upgraded", "ignored", "manual", "groups", "posters", "nsfw"):
                tab = "pending"
            self._send_json(200, get_api_state(tab, (qs.get("sig") or [""])[0]))
            return
        if parsed.path == "/api/shoko/search":
            q = (qs.get("q") or [""])[0].strip()
            is_global = (qs.get("global") or ["0"])[0] in ("1", "true", "yes")
            self._send_json(200, {"items": clients.shoko_search_series(q, local_only=(not is_global)) if q else []})
            return
        if parsed.path == "/api/shoko/episodes":
            sid_raw = (qs.get("series_id") or [""])[0]
            if not sid_raw.isdigit():
                self._send_json(400, {"error": "Invalid series_id"})
                return
            try:
                self._send_json(200, {"series_id": int(sid_raw), "episodes": clients.shoko_list_episodes(int(sid_raw))})
            except Exception as e:
                self._send_json(500, {"error": str(e), "episodes": []})
            return
        if parsed.path == "/api/audit/remap_preview":
            is_all = (qs.get("all") or ["0"])[0] in ("1", "true")
            title = (qs.get("series") or [""])[0].strip()
            try:
                self._send_json(200, audit.build_all_remap_preview() if is_all else audit.build_remap_plan(title))
            except Exception as e:
                self._send_json(500, {"error": str(e), "mount_ok": False, "plan": [], "skipped": []})
            return
        if parsed.path == "/missing":
            from . import missing
            try:
                body, code = missing.page().encode("utf-8"), 200
            except Exception as e:
                body, code = f"The list couldn't be read: {type(e).__name__}. Sonarr or Radarr may be busy; reload in a minute.".encode("utf-8"), 500
            self.send_response(code)
            self.send_header("Content-Type", ("text/html" if code == 200 else "text/plain") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/jobs":
            self._send_json(200, jobs.snapshot())
            return
        if parsed.path == "/api/posters/img":
            sid, which = (qs.get("sid") or ["0"])[0], (qs.get("which") or ["ref"])[0]
            try:
                data = posters.image_for(int(sid), "ref" if which == "ref" else "cand", (qs.get("key") or [None])[0]) if sid.isdigit() else None
            except Exception:
                data = None
            if not data:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path == "/api/groups/collections":
            self._send_json(200, groups.collections_view())
            return
        if parsed.path == "/api/health":
            self._send_json(200, run_health_check())
            return
        if parsed.path == "/api/debug/report":
            n_tr = (qs.get("traces") or ["15"])[0]
            dl = (qs.get("download") or ["0"])[0] in ("1", "true")
            rep = engine.build_debug_report(int(n_tr) if n_tr.isdigit() else 15)
            body = json.dumps(rep, indent=2, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if dl:
                self.send_header("Content-Disposition", f'attachment; filename="shoko-matcher-debug-{time.strftime("%Y%m%d-%H%M")}.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/debug/triage":
            self._send_json(200, {"ok": True, "triage": llm_agent.generate_library_triage(engine.build_debug_report(15))})
            return
        if parsed.path.startswith("/api/trace/"):
            arg = parsed.path.split("/api/trace/", 1)[1].strip("/")
            with db.db_conn() as c:
                if arg == "failed":
                    rows = c.execute("SELECT t.trace_json FROM traces t JOIN proposals p ON p.file_id=t.file_id WHERE p.status='pending' AND p.confidence < 90 ORDER BY t.updated_at DESC LIMIT 10").fetchall()
                    out = [json.loads(r["trace_json"]) for r in rows]
                elif arg.isdigit():
                    row = c.execute("SELECT trace_json FROM traces WHERE file_id=?", (int(arg),)).fetchone()
                    out = json.loads(row["trace_json"]) if row else {"error": "No trace recorded yet"}
                else:
                    out = {"error": "Use /api/trace/<file_id> or /api/trace/failed"}
            body = json.dumps(out, indent=2, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path in _STATIC:
            name, ctype = _STATIC[parsed.path]
            try:
                with open(os.path.join(os.path.dirname(__file__), "static", name), "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = ui.UI_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        form = urllib.parse.parse_qs(raw)

        if self.path.split("?", 1)[0] == "/webhook/arr":
            try:
                body = json.loads(raw) if raw.strip() else {}
            except Exception:
                body = {}
            if not isinstance(body, dict):
                body = {}
            ev = str(body.get("eventType") or body.get("event") or "Import")
            telemetry.bump(f"webhook_{ev.lower()}")
            if ev.lower() == "test":
                self._send_json(200, {"ok": True, "msg": f"Shoko AI Matcher v{config.VERSION} webhook test OK"})
                return
            if ev.lower() == "grab":
                self._send_json(200, {"ok": True, "msg": audit.handle_arr_grab_webhook(body)})
                return
            clients.invalidate_arr_lists()   # series/movie added, renamed or moved: drop the 2-min list cache
            title = (body.get("series") or {}).get("title") or (body.get("movie") or {}).get("title") or ev
            fnames = []
            for key in ("movieFile", "episodeFile"):
                obj = body.get(key)
                if isinstance(obj, dict) and (obj.get("relativePath") or obj.get("path")):
                    fnames.append(obj.get("relativePath") or obj.get("path"))
            for obj in (body.get("episodeFiles") or []):
                if isinstance(obj, dict) and (obj.get("relativePath") or obj.get("path")):
                    fnames.append(obj.get("relativePath") or obj.get("path"))
            engine.schedule_webhook_scan(f"{ev}: {str(title)[:35]}", filenames=fnames)
            print(f"[WEBHOOK] {ev} ({title}) -> tracking {len(fnames)} file(s) until Shoko finishes hashing")
            self._send_json(200, {"ok": True, "msg": f"Waiting for Shoko to hash {len(fnames) or 1} file(s) ({ev})"})
            return

        if self.headers.get(UI_HEADER) != UI_HEADER_VALUE:
            self._send_json(403, {"ok": False, "msg": "Rejected: actions must come from the Shoko AI Matcher Web UI."})
            return

        if self.path == "/api/shoko/import_anidb":
            try:
                aid = int(form["anidb_id"][0])
                sid, sname = clients.shoko_ensure_anidb_series(aid)
                eps = clients.shoko_list_episodes(sid)
                self._send_json(200, {"series_id": sid, "name": sname, "episodes": eps, "msg": f"Imported AniDB #{aid} -> {sname} ({len(eps)} eps)"})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        msg = ""
        try:
            fid = int(form["file_id"][0]) if "file_id" in form and form["file_id"][0] else None
            if self.path == "/scan":
                _, msg = jobs.submit("scan", "Scan new files + Arr Guard audit", engine.run_scan, False)
            elif self.path == "/scan_all":
                _, msg = jobs.submit("scan_all", "Re-analyze all pending files", engine.run_scan, True)
            elif self.path == "/audit_arr":
                full = (form.get("full") or ["0"])[0] in ("1", "true")
                _, msg = jobs.submit("audit_full" if full else "audit_recent", "Full Library Audit" if full else "Queue + Recent Imports Audit", audit.run_arr_audit, full)
            elif self.path == "/audit_remap":
                if (form.get("all") or ["0"])[0] in ("1", "true"):
                    _, msg = jobs.submit("remap_all", "Remap all safe shows", audit.execute_all_sonarr_remaps)
                else:
                    title = (form.get("series") or [""])[0].strip()
                    _, msg = jobs.submit(f"remap:{title}", f"Remap {title}", audit.execute_sonarr_remap, title)
            elif self.path == "/audit_undo_remap":
                hid = int((form.get("history_id") or ["0"])[0])
                _, msg = jobs.submit(f"undo_remap:{hid}", f"Undo remap #{hid}", audit.undo_sonarr_remap, hid)
            elif self.path == "/audit_dismiss_show":
                title = (form.get("series") or [""])[0].strip()
                atype = (form.get("arr_type") or [""])[0].strip()
                with db.db_conn() as c:
                    cnt = c.execute("UPDATE arr_audits SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND title=? AND arr_type=?", (title, atype)).rowcount
                msg = f"Dismissed {cnt} alert(s) for {title}."
            elif self.path == "/audit_blocklist":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (akey,)).fetchone()
                if not r:
                    raise RuntimeError("Audit entry not found")
                qid = audit.blocklist_arr_queue_item(r["arr_type"], queue_id=r["queue_id"], download_id=r["download_id"], release_title=r["actual_label"], audit_key=akey)
                msg = f"Removed & blocklisted {r['arr_type']} queue #{qid} ({r['title']})."
            elif self.path == "/audit_rescue_queue":
                akey = (form.get("audit_key") or [""])[0]
                msg = audit.rescue_stuck_queue_item(akey)
            elif self.path == "/audit_delete_file":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (akey,)).fetchone()
                if not r:
                    raise RuntimeError("Audit entry not found")
                msg = audit.delete_arr_bad_file(r["arr_type"], r["arr_file_id"], audit_key=akey, trigger_search=False, blocklist=True)
            elif self.path == "/audit_delete_unmonitor":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (akey,)).fetchone()
                if not r:
                    raise RuntimeError("Audit entry not found")
                msg = audit.delete_arr_bad_file(r["arr_type"], r["arr_file_id"], audit_key=akey, trigger_search=False, blocklist=False, unmonitor=True)
            elif self.path == "/audit_delete_search":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    r = c.execute("SELECT * FROM arr_audits WHERE audit_key=?", (akey,)).fetchone()
                if not r:
                    raise RuntimeError("Audit entry not found")
                msg = audit.delete_arr_bad_file(r["arr_type"], r["arr_file_id"], audit_key=akey, trigger_search=True, blocklist=True)
            elif self.path == "/audit_dismiss":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    c.execute("UPDATE arr_audits SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (akey,))
                msg = "Dismissed audit alert."
            elif self.path == "/audit_reopen":
                akey = (form.get("audit_key") or [""])[0]
                with db.db_conn() as c:
                    r = c.execute("SELECT arr_type, title FROM arr_audits WHERE audit_key=?", (akey,)).fetchone()
                    if not r:
                        raise RuntimeError("Audit entry not found")
                    c.execute("UPDATE arr_audits SET status='open', updated_at=CURRENT_TIMESTAMP WHERE audit_key=?", (akey,))
                    c.execute("DELETE FROM ai_tasks WHERE task_key=?", (f"{r['arr_type']}|{r['title']}",))
                msg = f"Re-opened audit alert for {r['title']}."
            elif self.path == "/audit_reopen_suspect_alt":
                n_rows, n_shows = audit.reopen_suspect_alt_order()
                msg = f"Re-opened {n_rows} suspect ALT_ORDER alert(s) across {n_shows} show(s) for review." if n_rows else "No suspect ALT_ORDER alerts found."
            elif self.path == "/audit_clear_resolved":
                with db.db_conn() as c:
                    c.execute("DELETE FROM arr_audits WHERE status IN ('blocklisted', 'deleted', 'alt_order', 'remapped', 'rescued')")
                msg = "Cleared resolved audit entries."
            elif self.path == "/specials_now":
                from . import hunter
                _, msg = jobs.submit("specials", "Monitor OVA/movie specials", hunter.monitor_specials)
            elif self.path == "/hunt_now":
                from . import hunter
                _, msg = jobs.submit("hunt", "Release Hunter: missing episodes & movies", hunter.run, True)
            elif self.path == "/posters_scan":
                _, msg = jobs.submit("posters", "Find high-resolution posters (same artwork)", posters.scan)
            elif self.path == "/posters_pick":
                from . import posterpick
                _, msg = jobs.submit("poster_pick", "Best poster for every season and film", posterpick.start)
            elif self.path == "/posters_sync":
                _, msg = jobs.submit("posters_sync", "Push upgraded posters to Jellyfin", lambda: (True, posters.push_to_jellyfin(force=True) or "Nothing to push"))
            elif self.path == "/posters_apply_strong":
                _, msg = jobs.submit("posters_apply", "Apply strong poster matches", posters.apply_all_strong)
            elif self.path in ("/posters_apply", "/posters_undo", "/posters_dismiss"):
                sid = (form.get("sid") or ["0"])[0]
                if not sid.isdigit():
                    msg = "Missing series id"
                elif self.path == "/posters_apply":
                    _, msg = posters.apply(int(sid), key=(form.get("key") or [None])[0])
                elif self.path == "/posters_undo":
                    _, msg = posters.undo(int(sid))
                else:
                    _, msg = posters.dismiss(int(sid))
            elif self.path == "/nsfw_scan":
                _, msg = jobs.submit("nsfw", "Find 18+ tag suggestions", nsfw.scan, True)
            elif self.path == "/nsfw_apply_franchise":
                _, msg = nsfw.apply_franchise()
            elif self.path in ("/nsfw_apply", "/nsfw_reject", "/nsfw_undo"):
                sid = (form.get("sid") or ["0"])[0]
                if not sid.isdigit():
                    msg = "Missing series id"
                elif self.path == "/nsfw_apply":
                    _, msg = nsfw.apply(int(sid))
                elif self.path == "/nsfw_reject":
                    _, msg = nsfw.reject(int(sid))
                else:
                    _, msg = nsfw.undo(int(sid))
            elif self.path == "/groups_check":
                _, msg = jobs.submit("groups", "Check Shoko groups", groups.check)
            elif self.path == "/groups_ai":
                _, msg = jobs.submit("groups_ai", "AI review of Shoko groups", groups.ai_review)
            elif self.path == "/groups_apply_safe":
                _, msg = jobs.submit("groups_apply", "Apply safe Shoko group fixes", groups.apply_all_safe)
            elif self.path in ("/groups_apply", "/groups_undo"):
                fk = (form.get("fix_key") or [""])[0]
                _, msg = {"/groups_apply": groups.apply_fix, "/groups_undo": groups.undo_fix}[self.path](fk)
            elif self.path == "/groups_dismiss":
                _, msg = groups.dismiss_fix((form.get("fix_key") or [""])[0], (form.get("reason") or [""])[0])
            elif self.path in ("/groups_note", "/groups_lock", "/groups_pin", "/groups_ai_show", "/groups_versions"):
                ident = (form.get("id") or ["0"])[0]
                name = (form.get("name") or [""])[0][:200]
                if not ident.isdigit():
                    msg = "Missing collection/series id"
                elif self.path == "/groups_note":
                    _, msg = groups.set_note(int(ident), (form.get("note") or [""])[0], name)
                elif self.path == "/groups_lock":
                    _, msg = groups.set_lock(int(ident), (form.get("on") or [""])[0] == "1", name)
                elif self.path == "/groups_versions":
                    _, msg = groups.set_versions(int(ident), (form.get("on") or [""])[0] == "1", name)
                elif self.path == "/groups_pin":
                    _, msg = groups.set_pin(int(ident), (form.get("on") or [""])[0] == "1", name)
                else:
                    _, msg = jobs.submit(f"groups_ai_show_{ident}", f"AI review of the whole show '{name or ident}'", lambda g=int(ident): groups.ai_review_group(g))
            elif self.path == "/verify_fixes":
                _, msg = jobs.submit("verify_fixes", "Verify recent fixes & remaps", verify.verify_recent_fixes)
            elif self.path == "/ai_plan_tasks":
                only_t = (form.get("series") or [""])[0].strip() or None
                _, msg = jobs.submit(f"ai_plan:{only_t or '*'}", f"AI Task Planner ({only_t or 'all open shows'})", audit.run_ai_task_planner, only_t)
            elif self.path == "/ai_approve_task":
                tkey = (form.get("task_key") or [""])[0].strip()
                with db.db_conn() as c:
                    t = c.execute("SELECT action, title FROM ai_tasks WHERE task_key=?", (tkey,)).fetchone()
                if not t:
                    raise RuntimeError("AI task not found")
                if t["action"] in audit.HEAVY_AI_ACTIONS:
                    _, msg = jobs.submit(f"ai_task:{tkey}", f"AI task: {t['action'].replace('_', ' ')} for {t['title']}", audit.execute_approved_ai_task, tkey)
                else:
                    msg = audit.execute_approved_ai_task(tkey)
            elif self.path == "/ai_approve_safe":
                _, msg = jobs.submit("ai_approve_safe", "Approve all safe AI tasks (>=90%)", audit.execute_all_safe_nondestructive_tasks)
            elif self.path == "/job_cancel":
                _, msg = jobs.cancel((form.get("key") or [""])[0])
            elif self.path == "/override_add":
                rt = (form.get("rule_type") or [""])[0].strip()
                title = (form.get("title") or [""])[0].strip()
                def _opt_int(k):
                    v = (form.get(k) or [""])[0].strip()
                    return int(v) if v.lstrip("-").isdigit() else None
                db.add_override(rt, title=title, tvdb_id=_opt_int("tvdb_id"), tmdb_id=_opt_int("tmdb_id"), season=_opt_int("season"), anidb_id=_opt_int("anidb_id"), ep_offset=_opt_int("ep_offset") or 0, note=(form.get("note") or [""])[0])
                if rt == "ignore_audit" and title:
                    with db.db_conn() as c:
                        c.execute("UPDATE arr_audits SET status='dismissed', updated_at=CURRENT_TIMESTAMP WHERE status='open' AND LOWER(title)=LOWER(?)", (title,))
                msg = f"Saved override ({rt}) for {title or 'ID rule'}."
            elif self.path == "/override_delete":
                db.delete_override(int((form.get("id") or ["0"])[0]))
                msg = "Deleted override."
            elif self.path == "/ai_suggest_overrides":
                sugs = llm_agent.suggest_overrides_from_history()
                self._send_json(200, {"ok": True, "msg": f"AI proposed {len(sugs)} override rule(s).", "suggestions": sugs})
                return
            elif self.path == "/set_setting":
                k, v = (form.get("k") or [""])[0], (form.get("v") or [""])[0]
                if k not in config.ALLOWED_SETTINGS:
                    raise ValueError(f"Unsupported setting: {k}")
                db.set_setting(k, v)
                msg = f"Saved {k} = {v}"
                if k == "group_big_model" and v == "true" and config.LLM_OPENAI_URL:
                    msg = f"Reasoning on: {config.LLM_OPENAI_MODEL} answers the grouping AI with thinking turned on (no extra download)"
                elif k == "group_big_model" and v == "true":
                    if not clients.model_info(config.REASON_MODEL)[0]:
                        _, jm = jobs.submit("pull_reason_model", f"Download {config.REASON_MODEL}",
                                            lambda: clients.pull_model(config.REASON_MODEL, lambda t: config.set_state(progress=t)))
                        msg = f"Reasoning model on. {config.REASON_MODEL} isn't downloaded yet: {jm} (until it's ready, the fast model answers)"
                    else:
                        msg = f"Reasoning model on: {config.REASON_MODEL} with thinking answers the grouping AI (falls back to {config.OLLAMA_MODEL} when RAM is short)"
            elif self.path == "/manual_link" and fid:
                sid = int(form["series_id"][0])
                sname = (form.get("series_name") or [""])[0].strip()
                eids = sorted({int(x.strip()) for x in (form.get("episode_ids") or [""])[0].split(",") if x.strip().isdigit()})
                if not eids:
                    raise ValueError("No valid episode_ids provided")
                http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Link", payload={"EpisodeIDs": eids})
                ep_map = {}
                try:
                    for e in clients.shoko_list_episodes(sid):
                        ep_map[e["episode_id"]] = f"{e['type']} {e['number']} - {e['title']}".strip(" -")
                except Exception:
                    pass
                if not sname:
                    try:
                        sname = http_pool.shoko_req("GET", f"/api/v3/Series/{sid}", timeout=10).get("Name") or f"Series #{sid}"
                    except Exception:
                        sname = f"Series #{sid}"
                label = " + ".join(ep_map.get(eid, f"Ep#{eid}") for eid in eids)
                with db.db_conn() as c:
                    prev = c.execute("SELECT rel_path, series_name, episode_label, confidence, source FROM proposals WHERE file_id=?", (fid,)).fetchone()
                    if prev:
                        c.execute("INSERT INTO feedback_log (file_id, action, rel_path, prev_series, prev_episode, prev_conf, prev_source, new_series, new_episode) VALUES (?, 'manual_pick', ?, ?, ?, ?, ?, ?, ?)",
                                  (fid, prev["rel_path"], prev["series_name"], prev["episode_label"], prev["confidence"], prev["source"], sname, label))
                        c.execute("UPDATE proposals SET series_id=?, series_name=?, episode_id=?, episode_ids_json=?, anidb_id=NULL, range_start=NULL, range_end=NULL, episode_label=?, confidence=100, source='Manual Pick', meta_flag='', reason='Manually linked via Episode Picker', status='approved', updated_at=CURRENT_TIMESTAMP WHERE file_id=?",
                                  (sid, sname, eids[0], json.dumps(eids), label, fid))
                    else:
                        c.execute("INSERT INTO proposals (file_id, rel_path, filename, series_id, series_name, episode_id, episode_ids_json, episode_label, confidence, source, meta_flag, reason, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 100, 'Manual Pick', '', 'Manually linked via Episode Picker', 'approved', CURRENT_TIMESTAMP)",
                                  (fid, f"File#{fid}", f"File#{fid}", sid, sname, eids[0], json.dumps(eids), label))
                config.ttl_invalidate("manual_links")
                msg = f"Manually linked File #{fid} -> {sname} ({label})"
            elif self.path == "/avdump_all":
                cnt = sum(1 for f in clients.get_shoko_files("Unrecognized") if clients.queue_avdump_file(int(f["ID"]), force=True))
                msg = f"Queued {cnt} unrecognized file(s) for AVDump."
            elif self.path == "/avdump_one" and fid:
                clients.queue_avdump_file(fid, force=True)
                msg = f"Queued AVDump for File #{fid}."
            elif self.path == "/rescan_manual_all":
                tm, qm, _ = clients.rescan_manual_links(force_all=True)
                msg = f"Queued {qm}/{tm} manual link(s) for AniDB hash check."
            elif self.path == "/rescan_manual_one" and fid:
                http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Rescan?priority=true")
                msg = f"Queued AniDB hash check for File #{fid}."
            elif self.path == "/unlink_manual" and fid:
                http_pool.shoko_req("DELETE", f"/api/v3/File/{fid}/Link")
                config.ttl_invalidate("manual_links")
                msg = f"Unlinked File #{fid}."
            elif self.path == "/import_anidb":
                aid = int(form["anidb_id"][0])
                sid, sname = clients.shoko_ensure_anidb_series(aid)
                _, qmsg = jobs.submit("scan_all", "Re-analyze all pending files", engine.run_scan, True)
                msg = f"Imported AniDB #{aid} -> Shoko #{sid} ({sname}). {qmsg}"
            elif self.path == "/resolve_dup" and fid:
                from . import dupres
                pl = dupres.plan(fid)
                if not pl:
                    raise ValueError("Not a resolvable duplicate: both copies must be Sonarr files and the episode must have exactly one other file")
                msg = dupres.apply(pl)
            elif self.path == "/approve" and fid:
                with db.db_conn() as c:
                    r = c.execute("SELECT * FROM proposals WHERE file_id=?", (fid,)).fetchone()
                if r:
                    msg = engine.approve_proposal_row(r)
                    with db.db_conn() as c:
                        c.execute("UPDATE proposals SET status='approved', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", (fid,))
            elif self.path == "/approve_high":
                with db.db_conn() as c:
                    rows = c.execute("SELECT * FROM proposals WHERE status='pending' AND confidence >= 95 AND COALESCE(meta_flag,'') != 'wrong_metadata' AND (episode_id IS NOT NULL OR (anidb_id IS NOT NULL AND range_start IS NOT NULL))").fetchall()
                ok, skipped, failed, used_eids, used_ranges, approved_ids = 0, 0, 0, set(), set(), []
                for r in rows:
                    eids = json.loads(r["episode_ids_json"]) if r["episode_ids_json"] else ([int(r["episode_id"])] if r["episode_id"] else [])
                    rng_key = (r["anidb_id"], r["range_start"], r["range_end"] or r["range_start"]) if (not eids and r["anidb_id"] and r["range_start"]) else None
                    if (eids and any(e in used_eids for e in eids)) or (rng_key and rng_key in used_ranges):
                        skipped += 1
                        continue
                    try:
                        engine.approve_proposal_row(r)
                        used_eids.update(eids)
                        if rng_key:
                            used_ranges.add(rng_key)
                        approved_ids.append((r["file_id"],))
                        ok += 1
                    except Exception as ex:
                        failed += 1
                        print(f"[WARN] approve_high failed for File #{r['file_id']}: {ex}")
                if approved_ids:
                    with db.db_conn() as c:
                        c.executemany("UPDATE proposals SET status='approved', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", approved_ids)
                msg = f"Approved & linked {ok} high-confidence (>=95%) file(s)." + (f" (Skipped {skipped} dup)" if skipped else "") + (f" ({failed} failed)" if failed else "")
            elif self.path == "/undo" and fid:
                http_pool.shoko_req("DELETE", f"/api/v3/File/{fid}/Link")
                with db.db_conn() as c:
                    prev = c.execute("SELECT rel_path, series_name, episode_label, confidence, source FROM proposals WHERE file_id=?", (fid,)).fetchone()
                    if prev:
                        c.execute("INSERT INTO feedback_log (file_id, action, rel_path, prev_series, prev_episode, prev_conf, prev_source) VALUES (?, 'undo', ?, ?, ?, ?, ?)",
                                  (fid, prev["rel_path"], prev["series_name"], prev["episode_label"], prev["confidence"], prev["source"]))
                    c.execute("UPDATE proposals SET status='pending', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", (fid,))
                msg = f"Unlinked File #{fid} and moved back to Pending."
            elif self.path == "/rescan" and fid:
                http_pool.shoko_req("POST", f"/api/v3/File/{fid}/Rescan?priority=true")
                msg = f"Queued AniDB hash rescan for File #{fid}."
            elif self.path == "/ignore" and fid:
                with db.db_conn() as c:
                    c.execute("UPDATE proposals SET status='ignored', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", (fid,))
                msg = f"Ignored File #{fid}."
            elif self.path == "/requeue" and fid:
                with db.db_conn() as c:
                    c.execute("UPDATE proposals SET status='pending', updated_at=CURRENT_TIMESTAMP WHERE file_id=?", (fid,))
                msg = f"Moved File #{fid} back to Pending."
        except Exception as e:
            msg = f"Action failed: {e}"
        self._send_json(200, {"msg": msg})


def _origin_backfill_once():
    """Remaps made before v10.14 left Sonarr without their files' origins: recover them once from Sonarr history."""
    if db.get_setting("origin_backfill_v1", "") == "done" or not config.ANIME_SONARR_URL:
        return
    try:
        from . import origin
        n, skipped = origin.backfill_remaps()
        db.set_setting("origin_backfill_v1", "done")
        config.diag_log("REMAP", f"Recovered the origin of {n} previously remapped file(s) from Sonarr history ({skipped} skipped)")
    except Exception as ex:
        print(f"[WARN] Origin backfill failed (will retry next start): {ex}")


def start_server():
    telemetry.install()
    db.init_db()
    threading.Thread(target=engine.scheduler_loop, daemon=True).start()
    threading.Thread(target=queue_watcher_loop, daemon=True).start()
    threading.Thread(target=_origin_backfill_once, daemon=True).start()
    signalr.start_signalr_listener()
    print(f"shoko-ai-matcher v{config.VERSION} ready on http://0.0.0.0:{config.PORT} (model={config.OLLAMA_MODEL}, vram_budget={config.VRAM_PAUSE_MB}MiB, llm_threads={config.LLM_NUM_THREAD or 'ollama default'})")
    ThreadingHTTPServer(("0.0.0.0", config.PORT), WebHandler).serve_forever()
