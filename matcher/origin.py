"""Where a Sonarr episode file came from, kept across the matcher's own remaps.

Sonarr has no API that moves a file to another episode. The remapper renames the file on disk and rescans, and
Sonarr then sees a deleted file and a new, unknown one: the new record has no scene name, original path or link to
the grab, and Sonarr ignores any attempt to write those back. Its history still holds them, but under the episode
the file was first imported into, which after a swap is another file's slot. So the matcher records the origin of
every file it moves (release name, download id, original path, release group) against the file's new id, and
everything that reads a file's origin (the release checks, finding the grab to blocklist) asks here first.
"""
import os

from . import db, http_pool

_FIELDS = ("source_title", "download_id", "dropped_path", "scene_name", "original_file_path", "release_group")


def get(arr_type, ep_file_id):
    if not ep_file_id:
        return None
    try:
        with db.db_conn() as c:
            r = c.execute("SELECT * FROM arr_file_origin WHERE arr_type=? AND ep_file_id=?", (arr_type, int(ep_file_id))).fetchone()
        return dict(r) if r else None
    except Exception:
        return None


def _put(arr_type, series_id, ep_file_id, file_name, o, via):
    with db.db_conn() as c:
        c.execute(
            "INSERT INTO arr_file_origin (arr_type, series_id, ep_file_id, file_name, source_title, download_id, dropped_path, "
            "scene_name, original_file_path, release_group, via, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(arr_type, ep_file_id) DO UPDATE SET series_id=excluded.series_id, file_name=excluded.file_name, "
            "source_title=excluded.source_title, download_id=excluded.download_id, dropped_path=excluded.dropped_path, "
            "scene_name=excluded.scene_name, original_file_path=excluded.original_file_path, release_group=excluded.release_group, "
            "via=excluded.via, updated_at=CURRENT_TIMESTAMP",
            (arr_type, int(series_id), int(ep_file_id), file_name, *[o.get(k) or None for k in _FIELDS], via))


def _bn(p):
    return os.path.basename(str(p or "").replace("\\", "/")).lower()


def import_records(series_id):
    """Sonarr import history for a series, with each import's later file names (renames) resolved.
    -> list of {"names": {basename, ...}, "file_id", "source_title", "download_id", "dropped_path"}"""
    h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history/series?seriesId={int(series_id)}", timeout=30)
    recs = h.get("records", []) if isinstance(h, dict) else (h or [])
    recs.sort(key=lambda r: str(r.get("date") or ""))
    renamed = {}   # old basename -> new basename
    for r in recs:
        if str(r.get("eventType") or "").lower() == "episodefilerenamed":
            d = r.get("data") or {}
            old, new = _bn(d.get("sourcePath") or d.get("sourceRelativePath")), _bn(d.get("path") or d.get("relativePath"))
            if old and new:
                renamed[old] = new
    out = []
    for r in recs:
        if str(r.get("eventType") or "").lower() not in ("downloadfolderimported", "3"):
            continue
        d = r.get("data") or {}
        names, cur, hops = set(), _bn(d.get("importedPath")), 0
        while cur and cur not in names and hops < 20:
            names.add(cur)
            cur, hops = renamed.get(cur), hops + 1
        out.append({"names": names, "file_id": str(d.get("fileId") or ""), "source_title": r.get("sourceTitle") or "",
                    "download_id": r.get("downloadId") or "", "dropped_path": d.get("droppedPath") or ""})
    return out


def capture(series_id, ef, imports=None):
    """Origin of an existing Sonarr episode file: an earlier record of ours, else Sonarr's own fields, else its
    import in history (matched by file id or by any name it has had)."""
    known = get("sonarr", ef.get("id"))
    if known and (known.get("source_title") or known.get("scene_name")):
        return {k: known.get(k) for k in _FIELDS}
    o = {"scene_name": ef.get("sceneName") or "", "original_file_path": ef.get("originalFilePath") or "",
         "release_group": ef.get("releaseGroup") or ""}
    try:
        imports = imports if imports is not None else import_records(series_id)
    except Exception:
        imports = []
    bn, fid = _bn(ef.get("path") or ef.get("relativePath")), str(ef.get("id") or "")
    hit = next((i for i in reversed(imports) if fid and i["file_id"] == fid), None) or \
        next((i for i in reversed(imports) if bn and bn in i["names"]), None)
    if hit:
        o.update(source_title=hit["source_title"], download_id=hit["download_id"], dropped_path=hit["dropped_path"])
    return o


def rebind_by_slot(series_id, moved, via="remap"):
    """After a rescan: give each moved file's origin to the episode file now in its destination slot.
    moved = [(origin, (season, episode))]. -> number recorded"""
    eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={int(series_id)}", timeout=30) or []
    efs = {int(e["id"]): e for e in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={int(series_id)}", timeout=30) or [])}
    slot_ef = {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)): e.get("episodeFileId") for e in eps}
    n = 0
    for o, slot in moved:
        efid = slot_ef.get(tuple(slot))
        if not efid or not any(o.get(k) for k in _FIELDS):
            continue
        ef = efs.get(int(efid)) or {}
        _put("sonarr", series_id, efid, os.path.basename(ef.get("path") or ""), o, via)
        n += 1
    return n


def backfill_remaps():
    """Origins for remaps made before the matcher recorded them, from Sonarr's import history and the remap journal.
    Only a file still in its destination slot since the remap (added within 30 minutes of it) is given an origin.
    -> (recorded, skipped)"""
    import datetime
    import json
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM remap_history WHERE status='applied' ORDER BY id")]
    done = skipped = 0
    for r in rows:
        try:
            moves = json.loads(r["moves_json"] or "[]")
            sid = int(r["series_id"])
            imports = import_records(sid)
            eps = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode?seriesId={sid}", timeout=30) or []
            efs = {int(e["id"]): e for e in (http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=30) or [])}
            slot_ef = {(int(e.get("seasonNumber") or 0), int(e.get("episodeNumber") or 0)): e.get("episodeFileId") for e in eps}
            when = datetime.datetime.fromisoformat(str(r["created_at"]).replace(" ", "T")).replace(tzinfo=datetime.timezone.utc)
        except Exception as ex:
            print(f"[WARN] Origin backfill: remap #{r['id']} unreadable: {ex}")
            continue
        for m in moves:
            import re as _re
            se = _re.search(r"S(\d{1,2})E(\d{1,4})", os.path.basename(m.get("dst") or ""), _re.I)
            efid = slot_ef.get((int(se.group(1)), int(se.group(2)))) if se else None
            ef = efs.get(int(efid)) if efid else None
            if not ef or get("sonarr", efid):
                skipped += 1
                continue
            try:
                added = datetime.datetime.fromisoformat(str(ef.get("dateAdded")).replace("Z", "+00:00"))
            except Exception:
                added = None
            if not added or abs((added - when).total_seconds()) > 1800:
                skipped += 1      # replaced since the remap: not the file we moved
                continue
            src_bn = _bn(m.get("src"))
            hit = next((i for i in reversed(imports) if src_bn and src_bn in i["names"]), None)
            if not hit:
                skipped += 1
                continue
            o = {"source_title": hit["source_title"], "download_id": hit["download_id"], "dropped_path": hit["dropped_path"],
                 "release_group": ef.get("releaseGroup") or ""}
            _put("sonarr", sid, efid, os.path.basename(ef.get("path") or ""), o, "remap-backfill")
            done += 1
    return done, skipped
