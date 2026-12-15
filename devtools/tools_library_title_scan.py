"""Release-title check over every file already in Sonarr (not shipped; read-only; run inside the container).

For each episode file, the name it arrived under (scene name, original file name, the import's release name, or the
matcher's recorded origin for remapped files) is checked against its series. argv[1] = output jsonl.
"""
import json
import os
import sys

from matcher import audit, http_pool, origin

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/library_title.jsonl"
lib = audit._sonarr_title_library()
series = http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60)
n_files = n_named = 0
flags = []
for i, s in enumerate(series, 1):
    if not (s.get("statistics") or {}).get("episodeFileCount"):
        continue
    try:
        efs = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={s['id']}", timeout=60) or []
        imports = origin.import_records(s["id"])
    except Exception as ex:
        print(f"skip {s.get('title')}: {ex}", flush=True)
        continue
    tgt = lib.get(s.get("title") or "") or {"title": s.get("title"), "alt_titles": [], "tvdb_id": s.get("tvdbId")}
    for ef in efs:
        n_files += 1
        o = origin.capture(s["id"], ef, imports)
        names = [x for x in (o.get("source_title"), o.get("scene_name"), os.path.basename(str(o.get("original_file_path") or "")),
                             os.path.basename(str(o.get("dropped_path") or ""))) if x]
        if not names:
            continue
        n_named += 1
        for nm in names:
            sev, why = audit.release_names_other_show(nm, tgt, list(lib.values()))
            if sev:
                flags.append({"series": s.get("title"), "file": os.path.basename(ef.get("path") or ""), "name": nm, "sev": sev, "why": why})
                break
    if i % 200 == 0:
        print(f"{i}/{len(series)} series, {n_files} files, {len(flags)} flagged", flush=True)
with open(OUT, "w") as fh:
    for f in flags:
        fh.write(json.dumps(f, ensure_ascii=False) + "\n")
print(f"done: {n_files} files, {n_named} with an origin name, {len(flags)} flagged "
      f"({sum(1 for f in flags if f['sev'] == 'blatant')} blatant)", flush=True)
