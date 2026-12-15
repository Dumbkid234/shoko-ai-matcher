"""Dry-run replay of the deterministic file matcher (not shipped; run inside the container).

For every file the app linked (approved / anidb_upgraded / undone by the owner), the deterministic pass is run again
with Shoko's episodes treated as free (the file's own link hidden) and every write blocked. The answer is compared
with the file's current links in Shoko (which include the owner's and AniDB's corrections). Results: /tmp/match_replay.jsonl
"""
import json
import sys
import time

from matcher import audit, clients, db, engine, http_pool, mappings, parser

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/match_replay.jsonl"
ONLY = {int(x) for x in sys.argv[2].split(",")} if len(sys.argv) > 2 and sys.argv[2] else None

# ---- dry run: no writes to Shoko, no imports, episodes look free
_orig_req = http_pool.shoko_req


def _ro_req(method, path, *a, **k):
    if method.upper() != "GET":
        raise RuntimeError(f"dry run: blocked {method} {path}")
    return _orig_req(method, path, *a, **k)


http_pool.shoko_req = _ro_req
clients.http_pool.shoko_req = _ro_req
_orig_eps = clients.shoko_list_episodes


def _free_eps(*a, **k):
    eps = _orig_eps(*a, **k)
    return [dict(e, has_file=False, file_count=0) for e in eps]


clients.shoko_list_episodes = _free_eps
engine.clients.shoko_list_episodes = _free_eps


def _no_import(*a, **k):
    raise RuntimeError("dry run: no auto-import")


clients.shoko_ensure_anidb_series = _no_import


def truth(fid):
    """The file's current episode links in Shoko, or None when the file is gone."""
    try:
        f = _orig_req("GET", f"/api/v3/File/{fid}?include=XRefs", timeout=20)
    except Exception:
        return None
    return sorted(int(e["ID"]) for s in (f.get("SeriesIDs") or []) for e in (s.get("EpisodeIDs") or []))


with db.db_conn() as c:
    rows = [dict(r) for r in c.execute(
        "SELECT file_id, rel_path, filename, episode_ids_json, episode_id, source, status, meta_flag FROM proposals "
        "WHERE status IN ('approved','anidb_upgraded')")]
    undone = {r["file_id"] for r in c.execute("SELECT file_id FROM feedback_log WHERE action IN ('undo','anidb_corrected')")}
if ONLY:
    rows = [r for r in rows if r["file_id"] in ONLY]

arr_idx = clients.ArrIndex()
mappings.MAPPINGS.refresh_if_needed()
mapping_idx = mappings.MAPPINGS
cache = clients.ScanCache()
done = 0
with open(OUT, "w") as out:
    for r in rows:
        fid, rel_path = r["file_id"], r["rel_path"]
        filename = r["filename"] or rel_path.rsplit("/", 1)[-1]
        t0 = time.time()
        rec = {"file_id": fid, "rel_path": rel_path[-140:], "status": r["status"], "flag": r["meta_flag"], "orig_source": r["source"],
               "owner_touched": fid in undone}
        try:
            rec["truth"] = truth(fid)
            path_ids = parser.extract_path_ids(rel_path)
            arr_hint = arr_idx.lookup(rel_path, filename, path_ids)
            mi = clients.shoko_mediainfo(fid, cache=cache) if arr_hint else None
            if arr_hint:
                w = audit.validate_arr_source(arr_hint, filename, mi)
                if w:
                    arr_hint["arr_warning"] = w
            cands, idv, gu, alh = engine.gather_candidates(rel_path, filename, arr_hint, path_ids, mapping_idx, cache=cache)
            m, _imp = engine.try_deterministic_match(arr_hint, idv, filename, mapping_idx, gu, mi=mi, cache=cache)
            if m:
                eids = m.get("episode_ids") or ([m["episode_id"]] if m.get("episode_id") else [])
                rec.update(got=sorted(int(x) for x in eids), source=m.get("source"), conf=m.get("confidence"), label=m.get("episode_label"))
            else:
                rec["got"] = None
            rec["arr_eps"] = [(e.get("season"), e.get("episode"), e.get("absolute"), e.get("air_date")) for e in (arr_hint or {}).get("episodes") or []][:3]
        except Exception as ex:
            rec["error"] = str(ex)[:200]
        rec["ok"] = rec.get("truth") is not None and rec.get("got") == rec.get("truth")
        rec["s"] = round(time.time() - t0, 2)
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        done += 1
print(f"replayed {done}", flush=True)
