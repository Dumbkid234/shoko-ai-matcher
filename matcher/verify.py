"""Check that recently resolved audit alerts and applied remaps really fixed things.

Read-only: it re-runs the ED2K-vs-*Arr comparison on every file of each affected show as the
show is *now* in Sonarr/Radarr and Shoko, without writing audit rows (resolved audit keys are
never re-opened by the normal audit, so a fix that didn't work would otherwise stay invisible).
"""
import json
import os
import re
import time
import urllib.parse

from . import audit, clients, config, db, http_pool, mappings, parser

RESOLVED = ("remapped", "deleted", "blocklisted", "rescued", "alt_order")
_RE_SLOT = re.compile(r"S(\d{1,2})E(\d{1,4})", re.I)
_last = {"ran_at": None, "summary": None, "shows": [], "remaps": []}


def last_result():
    return dict(_last)


def _shoko_file_for(rel_path):
    """Find the Shoko file (with XRefs) for an *Arr file path; None if Shoko hasn't got it."""
    bn = os.path.basename((rel_path or "").replace("\\", "/"))
    if not bn:
        return None
    data = http_pool.shoko_req("GET", f"/api/v3/File/PathEndsWith/{urllib.parse.quote(bn, safe='')}", timeout=10)
    items = data.get("List", []) if isinstance(data, dict) else (data or [])
    if not items:
        return None
    return http_pool.shoko_req("GET", f"/api/v3/File/{int(items[0]['ID'])}?include=XRefs&include=AbsolutePaths", timeout=10)


def _check_file(arr_type, arr_file_id, rel_path, arr_idx, cache):
    """-> ('ok'|'mismatch'|'not_in_shoko'|'no_anidb', [hits])"""
    try:
        f = _shoko_file_for(rel_path)
    except Exception:
        f = None
    if not f or not f.get("ID"):
        return "not_in_shoko", []
    if not f.get("SeriesIDs"):
        return "no_anidb", []
    hits = audit._audit_single_shoko_file_vs_arr(f, arr_idx, mappings.MAPPINGS, cache, set())
    hits = [h for h in hits if h.get("arr_type") == arr_type and (h.get("arr_file_id") in (None, arr_file_id))]
    return ("mismatch" if hits else "ok"), hits


def _remap_journal_check(row):
    """Every moved file must still be at its destination (Sonarr may have renamed it after SxxEyy)."""
    moves = json.loads(row.get("moves_json") or "[]")
    missing = []
    for m in moves:
        dst = m.get("dst") or ""
        if os.path.exists(dst):
            continue
        ms, d_dir = parser._RE_SE.search(os.path.basename(dst)), os.path.dirname(dst)
        found = False
        if ms and os.path.isdir(d_dir):
            tag = f"s{int(ms.group(1)):02d}e{int(ms.group(2)):02d}"
            found = any(tag in fn.lower() for fn in os.listdir(d_dir))
        if not found:
            missing.append(os.path.basename(dst))
    leftover = [d for d in ("_remap_tmp", "_remap_undo_tmp") if os.path.isdir(os.path.join(row.get("path") or "", d))]
    return {"moves": len(moves), "missing_after_move": missing[:10], "leftover_temp_dirs": leftover}


def verify_recent_fixes(days=7, max_shows=60):
    t0 = time.time()
    _, rearm_msg = audit.restore_missed_researches()   # fix unmonitored re-download slots first, then check
    mappings.MAPPINGS.refresh_if_needed()
    clients.invalidate_arr_lists()
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - days * 86400))
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute(
            f"SELECT * FROM arr_audits WHERE status IN ({','.join('?' * len(RESOLVED))}) AND updated_at >= ? ORDER BY updated_at DESC",
            (*RESOLVED, cutoff)).fetchall()]
        remaps = [dict(r) for r in c.execute("SELECT * FROM remap_history WHERE status='applied' AND created_at >= ? ORDER BY id DESC", (cutoff,)).fetchall()]

    groups = {}
    for r in rows:
        g = groups.setdefault((r["arr_type"], r["title"]), {"arr_type": r["arr_type"], "title": r["title"], "resolved": {}, "deleted_slots": [], "last_fixed": r["updated_at"]})
        g["resolved"][r["status"]] = g["resolved"].get(r["status"], 0) + 1
        if r["status"] in ("deleted", "blocklisted") and r.get("stage") != "pre_rename":
            g["deleted_slots"].append(r.get("target_label") or "")
    for rm in remaps:
        g = groups.setdefault(("sonarr", rm["title"]), {"arr_type": "sonarr", "title": rm["title"], "resolved": {}, "deleted_slots": [], "last_fixed": rm["created_at"]})
        g["remap_id"] = rm["id"]

    arr_idx = clients.ArrIndex(load_history=True)
    cache = clients.ScanCache(max_entries=3000)
    sonarr = {s.get("title"): s for s in clients.sonarr_series_list()} if config.ANIME_SONARR_URL else {}
    radarr = {m.get("title"): m for m in clients.radarr_movie_list()} if config.ANIME_RADARR_URL else {}

    shows = []
    total = min(len(groups), max_shows)
    for idx, g in enumerate(list(groups.values())[:max_shows], 1):
        config.set_state(progress=f"Verifying fixes {idx}/{total}: {g['title']}")
        res = dict(g, files_checked=0, ok=0, mismatches=[], not_in_shoko=0, no_anidb=0, slots=[])
        alt_only = set(g["resolved"]) == {"alt_order"}
        try:
            if g["arr_type"] == "sonarr":
                s = sonarr.get(g["title"])
                if not s:
                    res["verdict"] = "show not in Sonarr any more"
                    shows.append(res)
                    continue
                sid = int(s["id"])
                efs = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=30) or []
                eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=30) or []
                slot_of = {}
                for e in eps:
                    if e.get("episodeFileId"):
                        slot_of.setdefault(int(e["episodeFileId"]), f"S{int(e.get('seasonNumber') or 0):02d}E{int(e.get('episodeNumber') or 0):02d}")
                for ef in efs:
                    st, hits = _check_file("sonarr", int(ef["id"]), ef.get("relativePath") or ef.get("path"), arr_idx, cache)
                    res["files_checked"] += 1
                    if st == "ok":
                        res["ok"] += 1
                    elif st == "not_in_shoko":
                        res["not_in_shoko"] += 1
                    elif st == "no_anidb":
                        res["no_anidb"] += 1
                    else:
                        for h in hits[:2]:
                            res["mismatches"].append({"slot": slot_of.get(int(ef["id"]), "?"), "severity": h.get("severity"), "stage": h.get("stage"),
                                                      "target": (h.get("target_label") or "")[:90], "shoko_says": (h.get("actual_label") or "")[:140], "reason": (h.get("reason") or "")[:200],
                                                      "same_episode": "no other slot fits better" in (h.get("reason") or "")})
                # Slots whose wrong file was deleted: re-downloaded yet?
                by_slot = {f"S{int(e.get('seasonNumber') or 0):02d}E{int(e.get('episodeNumber') or 0):02d}": e for e in eps}
                for lbl in g["deleted_slots"]:
                    m = _RE_SLOT.search(lbl or "")
                    e = by_slot.get(f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}") if m else None
                    if e is not None:
                        res["slots"].append({"slot": lbl[:60], "state": "has a new file (checked above)" if e.get("hasFile") else ("waiting for download" if e.get("monitored") else "empty, unmonitored (deliberately)")})
            else:
                mv = radarr.get(g["title"])
                if not mv:
                    res["verdict"] = "movie not in Radarr any more"
                    shows.append(res)
                    continue
                mf = mv.get("movieFile") or {}
                if mv.get("hasFile") and mf.get("id"):
                    st, hits = _check_file("radarr", int(mf["id"]), mf.get("relativePath") or mf.get("path"), arr_idx, cache)
                    res["files_checked"] = 1
                    res["ok"] = int(st == "ok")
                    res["not_in_shoko"] = int(st == "not_in_shoko")
                    res["no_anidb"] = int(st == "no_anidb")
                    for h in hits[:2]:
                        res["mismatches"].append({"slot": "movie", "severity": h.get("severity"), "stage": h.get("stage"), "target": (h.get("target_label") or "")[:90],
                                                  "shoko_says": (h.get("actual_label") or "")[:140], "reason": (h.get("reason") or "")[:200]})
                elif g["deleted_slots"]:
                    res["slots"].append({"slot": "movie", "state": "waiting for download" if mv.get("monitored") else "empty, unmonitored (deliberately)"})
        except Exception as ex:
            res["verdict"] = f"check failed: {str(ex)[:160]}"
            shows.append(res)
            continue
        if alt_only:
            res["verdict"] = "dismissed as alternate ordering (differences expected)" if res["mismatches"] else "OK"
        elif res["mismatches"] and all(m.get("severity") != "blatant" and m.get("same_episode")
                                       for m in res["mismatches"]):
            res["verdict"] = "OK (dates or titles differ, but it is the same episode and no other slot fits better)"
        elif res["mismatches"]:
            res["verdict"] = "PROBLEM: files still disagree with Shoko"
        elif res["files_checked"] and res["ok"] == 0:
            res["verdict"] = "unverified: Shoko has no AniDB data for these files yet"
        else:
            res["verdict"] = "OK"
        res["mismatches"] = res["mismatches"][:15]
        shows.append(res)

    remap_checks = []
    for rm in remaps:
        chk = _remap_journal_check(rm)
        chk.update({"id": rm["id"], "title": rm["title"], "applied_at": rm["created_at"], "files": rm["file_count"]})
        chk["verdict"] = "OK" if not chk["missing_after_move"] and not chk["leftover_temp_dirs"] else "PROBLEM"
        remap_checks.append(chk)

    bad = [s for s in shows if s.get("verdict", "").startswith(("PROBLEM", "check failed"))] + [r for r in remap_checks if r["verdict"] != "OK"]
    summary = (f"Verified {len(shows)} fixed show(s)/movie(s) and {len(remap_checks)} remap(s) in {round(time.time() - t0)}s: "
               + (f"{len(bad)} need a look (details in the Debug Report)." if bad else "all OK.")
               + (f" {rearm_msg}." if rearm_msg.startswith("Re-monitored") else ""))
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M:%S"), summary=summary,
                 shows=sorted(shows, key=lambda s: (not s.get("verdict", "").startswith("PROBLEM"), s["title"])), remaps=remap_checks)
    for s in bad:
        config.diag_log("VERIFY", f"{s.get('title')}: {s.get('verdict')}")
    config.set_state(progress=summary)
    return (not bad), summary
