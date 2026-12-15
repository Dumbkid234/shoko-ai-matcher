"""Release-title check against Sonarr's real grab history (not shipped; run inside the container).

Real grabs (release -> the series Sonarr grabbed it for) must pass: they measure false alarms.
Each release paired with a different, randomly chosen series is a simulated wrong grab: they measure detection.
argv[1] = output jsonl, argv[2] = max grabs (default 1500).
"""
import json
import random
import sys

from matcher import audit, http_pool

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/grab_title.jsonl"
MAX = int(sys.argv[2]) if len(sys.argv) > 2 else 1500

series = {s["id"]: s for s in http_pool.arr_req("sonarr", "GET", "/api/v3/series", timeout=60)}
grabs, page = [], 1
while len(grabs) < MAX:
    h = http_pool.arr_req("sonarr", "GET", f"/api/v3/history?eventType=1&pageSize=250&page={page}&sortKey=date&sortDirection=descending", timeout=60)
    recs = h.get("records") or []
    if not recs:
        break
    grabs += [r for r in recs if r.get("seriesId") in series and r.get("sourceTitle")]
    page += 1
grabs = grabs[:MAX]
print(f"{len(series)} series, {len(grabs)} grabs", flush=True)


def target(s):
    return {"title": s.get("title"), "alt_titles": [a.get("title") for a in s.get("alternateTitles") or [] if a.get("title")],
            "year": s.get("year"), "tvdb_id": s.get("tvdbId")}


random.seed(11)
ids = list(series)
fp = tp = n_wrong = 0
with open(OUT, "w") as out:
    for g in grabs:
        rel = g["sourceTitle"]
        right = series[g["seriesId"]]
        ok_v = audit.release_names_other_show(rel, target(right), [target(s) for s in series.values()])
        wrong = series[random.choice([i for i in ids if i != g["seriesId"]])]
        bad_v = audit.release_names_other_show(rel, target(wrong), [target(s) for s in series.values()])
        fp += bool(ok_v[0])
        n_wrong += 1
        tp += bool(bad_v[0])
        out.write(json.dumps({"rel": rel, "series": right.get("title"), "real_flag": ok_v, "fake_series": wrong.get("title"),
                              "fake_flag": bad_v}, ensure_ascii=False) + "\n")
print(f"real grabs flagged (false alarms): {fp}/{len(grabs)}  simulated wrong grabs caught: {tp}/{n_wrong}")
