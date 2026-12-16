"""Blind replay of grouping cases the owner already decided (not shipped; run inside the container).

For every AI suggestion the owner applied or dismissed, the series is put back where it was, the owner's own
decision about it is hidden from the model, and the case is decided again with the current logic. Applied =
the change should be proposed again; dismissed = it should be kept. Results go to /tmp/replay.jsonl.
"""
import json
import sys
import time

from matcher import db, groups

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/replay.jsonl"
SECOND = "--no-second" not in sys.argv
groups.SECOND_CHECK = SECOND

with db.db_conn() as c:
    cases = [dict(r) for r in c.execute(
        "SELECT fix_key, kind, status, detail_json FROM group_fixes WHERE kind IN ('ai','ai_split') "
        "AND status IN ('applied','dismissed') ORDER BY fix_key")]
print(f"{len(cases)} decided cases", flush=True)

_orig_fb = groups._feedback_examples
hidden = {"ids": set(), "names": set()}


def blind_feedback(limit=20, about=None):
    rows = _orig_fb(limit=200, about=about)
    keep = [r for r in rows if not any(n and n in r for n in hidden["names"])]
    return keep[:limit]


groups._feedback_examples = blind_feedback

lib = groups.Library()
done = set()
try:
    with open(OUT) as fh:
        done = {json.loads(line)["fix_key"] for line in fh if line.strip()}
except FileNotFoundError:
    pass

sids_all = set()
for cs in cases:
    d = json.loads(cs["detail_json"])
    sids_all |= {d["series_id"], *(d.get("cluster_ids") or [])}
lib.anilist_links([x for x in sids_all if x in lib.series])

for n, cs in enumerate(cases, 1):
    if cs["fix_key"] in done:
        continue
    d = json.loads(cs["detail_json"])
    sid = d["series_id"]
    if sid not in lib.series:
        continue
    strand = list(d.get("cluster_ids") or [sid])
    src, tgt, own = d.get("from_group"), d.get("to_group"), bool(d.get("own"))
    # put the strand back where it was when the case was asked
    saved = {x: lib.series[x]["group"] for x in strand if x in lib.series}
    for x, g in saved.items():
        lib.members[g].discard(x)
        lib.series[x]["group"] = src
        lib.members[src].add(x)
    lib.groups.setdefault(src, {"id": src, "name": d.get("from_name"), "custom": False})
    if tgt:
        lib.groups.setdefault(tgt, {"id": tgt, "name": d.get("to_name"), "custom": False})
    hidden["names"] = {d.get("series"), *(d.get("cluster") or [])} - {None}
    cands = [] if own else [tgt]
    split = strand if own else None
    t0 = time.time()
    rec = {"fix_key": cs["fix_key"], "series": d.get("series"), "owner": cs["status"],
           "proposed": "own" if own else f"move:{tgt}"}
    try:
        about = ([sid] + strand, [d.get("from_name") or "", d.get("to_name") or ""], d.get("series") or "")
        ctx = groups._case_context(lib, sid, "replay", cands, "replay of a decided case", split)
        v = groups._gate(lib, sid, groups._ask_case(ctx, about), cands, split)
        if v["action"] != "keep" and SECOND:
            v = groups._run_second_check(lib, sid, ctx, v, split, about)
        got = "own" if v["action"] == "own" else (f"move:{v['target']}" if v["action"] == "move" else "keep")
        rec.update(ai=got, reason=v.get("reason"), blocked=v.get("blocked"), second=v.get("second_check"),
                   cast=ctx.get("cast_overlap"), model=groups._model_note["used"])
        want = rec["proposed"] if cs["status"] == "applied" else "keep"
        rec["correct"] = (got == want) if cs["status"] == "applied" else (got == "keep" or got != rec["proposed"])
    except Exception as ex:
        rec["error"] = str(ex)[:200]
    rec["seconds"] = round(time.time() - t0)
    with open(OUT, "a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"{n}/{len(cases)} {rec.get('series')}: owner={rec['owner']} ai={rec.get('ai')} correct={rec.get('correct')} ({rec['seconds']}s)", flush=True)
    # restore the live layout for the next case
    for x, g in saved.items():
        lib.members[src].discard(x)
        lib.series[x]["group"] = g
        lib.members[g].add(x)

from matcher import clients
clients.unload_ollama()
print("done", flush=True)
