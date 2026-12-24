"""Replace library files without subtitles, never leaving an episode empty.

The old file stays where it is, plus a second name (hard link, '<file>.rawhold') that Sonarr, Shoko and Jellyfin ignore.
A replacement is downloaded for exactly those episodes. Once Sonarr has put it in, subcheck looks for subtitles in it:
found -> the old copy is dropped for good; none -> the new file goes and the old one is put back."""
import os
import time
import urllib.parse

from . import config, db, http_pool, subcheck

HOLD = ".rawhold"
PER_STEP = 8


def _table():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS raw_swap (file_id INTEGER PRIMARY KEY, series_id INTEGER, episode_id INTEGER, show TEXT, path TEXT, "
                  "release TEXT, state TEXT, note TEXT, at INTEGER)")


def start(series_id, show, files, release):
    """files: [(file id, path, episode id)]; release: a result of Sonarr's own search. Every file is checked again
    first: only one that has no subtitles is put up for replacement. -> how many"""
    _table()
    rows = []
    for fid, path, eid in files:
        ep = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(eid)}", timeout=30) or {}
        if int(ep.get("episodeFileId") or 0) != int(fid) or not os.path.isfile(path) or subcheck.tracks(path)[0]:
            continue
        if not os.path.exists(path + HOLD):
            os.link(path, path + HOLD)
        rows.append((int(fid), int(series_id), int(eid), show, path, release.get("title") or "", "wait", "", int(time.time())))
    if not rows:
        return 0
    http_pool.arr_req("sonarr", "POST", "/api/v3/release", payload={
        "guid": release.get("guid"), "indexerId": release.get("indexerId") or 0, "shouldOverride": True, "seriesId": int(series_id),
        "episodeIds": [r[2] for r in rows], "quality": release.get("quality"), "languages": release.get("languages") or []}, timeout=90)
    with db.db_conn() as c:
        c.executemany("INSERT OR REPLACE INTO raw_swap VALUES (?,?,?,?,?,?,?,?,?)", rows)
    config.diag_log("SUBS", f"'{show}': replacing {len(rows)} file(s) without subtitles with {release.get('title')}")
    return len(rows)


def plan_import(items, waiting):
    """Which files of a finished download go in: those Sonarr reads as exactly one waiting episode, the largest first
    when two claim the same one. items: Sonarr's manual import list; waiting: {episode id}. -> [item]"""
    best = {}
    for i in items:
        ids = [int(e["id"]) for e in i.get("episodes") or [] if e.get("id")]
        if len(ids) != 1 or ids[0] not in waiting or int(i.get("size") or 0) < 50e6 or not str(i.get("path") or "").lower().endswith((".mkv", ".mp4", ".avi")):
            continue
        if ids[0] not in best or int(i["size"]) > int(best[ids[0]]["size"]):
            best[ids[0]] = i
    return list(best.values())


def _import_waiting(rows):
    """Sonarr stops a replacement it doesn't rank above the old file: it is put in anyway."""
    q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000&includeUnknownSeriesItems=true", timeout=60) or {}
    want = {int(r["episode_id"]) for r in rows}
    titles = {r["release"] for r in rows}
    for dl in {x["downloadId"] for x in q.get("records") or [] if x.get("downloadId") and x.get("trackedDownloadState") in ("importBlocked", "importPending")
               and (int(x.get("episodeId") or 0) in want or x.get("title") in titles)}:
        if time.time() - _SENT.get(dl, 0) < 1800:
            continue
        mineq = [y for y in q["records"] if y.get("downloadId") == dl]
        sid = next((r["series_id"] for r in rows if any(int(y.get("episodeId") or 0) == r["episode_id"] or y.get("title") == r["release"] for y in mineq)), None)
        if not sid:
            continue
        mine = {int(r["episode_id"]) for r in rows if r["series_id"] == sid}
        items = http_pool.arr_req("sonarr", "GET", f"/api/v3/manualimport?downloadId={urllib.parse.quote(dl)}&seriesId={int(sid)}&filterExistingFiles=false", timeout=120) or []
        if items and not any(i.get("episodes") for i in items):   # 'Paradise Kiss 2005 Ep01.mkv': Sonarr can't read it, the number is plain
            from . import hunter
            eps = {int(e["id"]): e for e in http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(sid)}", timeout=60) or [] if int(e["id"]) in mine}
            named = [i for i in items if hunter._RE_FILE_EPNUM.search(os.path.basename(str(i.get("path") or ""))) and int(i.get("size") or 0) > 50e6]
            hunter._number_unread_files(named, eps)
        files = [{"path": i["path"], "seriesId": int(sid), "episodeIds": [int(i["episodes"][0]["id"])], "quality": i.get("quality"),
                  "languages": i.get("languages") or [], "releaseGroup": i.get("releaseGroup") or "", "downloadId": dl, "indexerFlags": 0}
                 for i in plan_import(items, mine)]
        if files:
            http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "ManualImport", "importMode": "auto", "files": files}, timeout=60)
            _SENT[dl] = time.time()


_SENT, _EMPTY = {}, {}


def _set(fid, state, note):
    with db.db_conn() as c:
        c.execute("UPDATE raw_swap SET state=?, note=?, at=? WHERE file_id=?", (state, note[:200], int(time.time()), int(fid)))


def step():
    """Every two minutes, from the queue watcher"""
    _table()
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM raw_swap WHERE state='wait'")]
    if not rows:
        return
    checked, open_rows = 0, []
    for r in rows:
        ep = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(r['episode_id'])}", timeout=30) or {}
        new = int(ep.get("episodeFileId") or 0)
        if new == int(r["file_id"]) or not ep.get("id"):
            open_rows.append(r)
            continue
        if checked >= PER_STEP:
            continue
        checked += 1
        hold = r["path"] + HOLD
        if not new:   # empty for a moment while Sonarr swaps the files; still empty 15 minutes on, the old file goes back
            if time.time() - _EMPTY.setdefault(r["file_id"], time.time()) < 900:
                continue
            _restore(r, None, "the slot was empty")
            continue
        path = (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{new}", timeout=30) or {}).get("path") or ""
        if not os.path.isfile(path):
            continue
        try:
            v, why = subcheck.check(path)
        except Exception as ex:
            v, why = "unsure", str(ex)
        if v == "yes":
            if os.path.exists(hold):
                os.remove(hold)
            with db.db_conn() as c:
                c.execute("INSERT INTO delete_log VALUES (?,?,?,?,?,?)", (int(time.time()), "sonarr", int(r["file_id"]), r["path"], "rawswap.step",
                                                                        f"no subtitles; replaced by {os.path.basename(path)} ({why})"[:500]))
            _set(r["file_id"], "done", why)
        elif v == "no":
            _restore(r, new, why)
        else:
            _set(r["file_id"], "unsure", why)   # both copies stay
    if open_rows:
        _import_waiting(open_rows)


def _restore(r, new, why):
    """The replacement has no subtitles either: the old file goes back under its own name."""
    hold = r["path"] + HOLD
    if not os.path.exists(hold):
        _set(r["file_id"], "unsure", "nothing held to put back")
        return
    if new:
        http_pool.arr_req("sonarr", "DELETE", f"/api/v3/episodefile/{int(new)}", timeout=120)
    if not os.path.exists(r["path"]):
        os.rename(hold, r["path"])
    http_pool.arr_req("sonarr", "POST", "/api/v3/command", payload={"name": "RescanSeries", "seriesId": int(r["series_id"])}, timeout=60)
    _set(r["file_id"], "restored", why)
    config.diag_log("SUBS", f"'{r['show']}': the replacement had no subtitles either, {os.path.basename(r['path'])} was put back")
