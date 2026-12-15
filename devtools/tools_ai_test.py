"""Blind test of the AI matching agent (not shipped; run inside the container, dry run).

Takes files whose correct link is known (Shoko's current links), hides the Sonarr/Radarr hint (the situation in which
the agent is used: a file the *arrs don't know), and lets the agent match them. Every write is blocked and episodes look
free. Measures accuracy and time per file. Results: argv[1] (jsonl).
"""
import json
import random
import sys
import time

from matcher import clients, db, engine, http_pool, mappings, parser

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ai_test.jsonl"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 30
SRC = sys.argv[3] if len(sys.argv) > 3 else "/tmp/pt/match_replay.jsonl"

_orig_req = http_pool.shoko_req


def _ro_req(method, path, *a, **k):
    if method.upper() != "GET":
        raise RuntimeError(f"dry run: blocked {method} {path}")
    return _orig_req(method, path, *a, **k)


http_pool.shoko_req = _ro_req
_orig_eps = clients.shoko_list_episodes
clients.shoko_list_episodes = lambda *a, **k: [dict(e, has_file=False, file_count=0) for e in _orig_eps(*a, **k)]


def _no_import(*a, **k):
    raise RuntimeError("dry run: no auto-import")


clients.shoko_ensure_anidb_series = _no_import

rows = [json.loads(l) for l in open(SRC) if l.strip()]
rows = [r for r in rows if r.get("ok") and r.get("truth")]
random.seed(7)
# stratify: regular episodes, specials/S00, films (no Arr episodes), long-runners
films = [r for r in rows if not r.get("arr_eps")]
specials = [r for r in rows if r.get("arr_eps") and r["arr_eps"][0][0] == 0]
regular = [r for r in rows if r not in films and r not in specials]
pick = random.sample(films, min(len(films), max(3, N // 6))) + random.sample(specials, min(len(specials), max(3, N // 6)))
pick += random.sample(regular, max(0, N - len(pick)))

mappings.MAPPINGS.refresh_if_needed()
cache = clients.ScanCache()
with open(OUT, "w") as out:
    for n, r in enumerate(pick, 1):
        fid, rel = r["file_id"], r["rel_path"]
        # rel_path was truncated in the replay file: read the full one
        with db.db_conn() as c:
            row = c.execute("SELECT rel_path, filename FROM proposals WHERE file_id=?", (fid,)).fetchone()
        rel, fname = row["rel_path"], row["filename"]
        t0 = time.time()
        rec = {"file_id": fid, "rel_path": rel[-120:], "truth": r["truth"], "kind": "film" if r in films else ("special" if r in specials else "episode")}
        try:
            path_ids = parser.extract_path_ids(rel)
            cands, idv, gu, alh = engine.gather_candidates(rel, fname, None, path_ids, mappings.MAPPINGS, cache=cache)
            turns = []
            m, _imp = engine.run_agent_match(fid, rel, fname, None, cands, gu, alh, mappings.MAPPINGS, cache=cache, trace_turns=turns)
            eids = sorted(int(x) for x in ((m or {}).get("episode_ids") or ([m["episode_id"]] if (m or {}).get("episode_id") else [])))
            rec.update(got=eids or None, conf=(m or {}).get("confidence"), reason=((m or {}).get("reason") or "")[:200], turns=len(turns), n_cands=len(cands))
        except Exception as ex:
            rec["error"] = str(ex)[:200]
        rec["ok"] = rec.get("got") == rec["truth"]
        rec["s"] = round(time.time() - t0, 1)
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        print(f"{n}/{len(pick)} {rec['kind']} ok={rec['ok']} conf={rec.get('conf')} {rec['s']}s {rel[-70:]}", flush=True)
clients.unload_ollama()
print("done", flush=True)
