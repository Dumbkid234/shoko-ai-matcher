"""Trackers set to 'freeleech only' in Prowlarr show a small part of what they have, until the whole site is freeleech for a
few days. BakaBT gave one result for Kinnikuman on Dec 24, 2026 and 28 the next day, a pack of all 137 episodes among them,
while the Hunter had put that show off for days after its last empty search. This notices the opening and has every
show and film such a tracker holds something for looked at again in the same run."""
import json
import re
import statistics
import time
import urllib.parse

from . import audit, config, db, http_pool, hunter

STATE = "freeleech_open"
MINUTES = 10          # of asking per run; the rest waits for the next one
_NO_VIDEO = re.compile(r"soundtrack|manga|artbook|artwork|audio|book|music", re.I)


def _prowlarr(path, timeout=60):
    return http_pool.http_json("GET", config.PROWLARR_URL + path, headers={"X-Api-Key": config.PROWLARR_KEY}, timeout=timeout)


def limited():
    """The trackers that are set to freeleech only. -> [(id, name)]"""
    return [(int(i["id"]), i.get("name") or "") for i in _prowlarr("/api/v1/indexer") or []
            if i.get("enable") and any(f.get("name") == "freeleechOnly" and f.get("value") is True for f in i.get("fields") or [])]


def opened(history, now_iso, day_ago_iso):
    """Its list of newest releases is half as long again as it was on the days before. history: Prowlarr's, any order. -> bool"""
    old, new = [], []
    for x in history or []:
        d = x.get("data") or {}
        if not x.get("successful") or d.get("query") or not str(d.get("queryResults") or "").isdigit():
            continue
        if x["date"] < day_ago_iso:
            old.append(int(d["queryResults"]))
        elif x["date"] <= now_iso:
            new.append((x["date"], int(d["queryResults"])))
    if len(old) < 20 or not new:
        return False
    usual = statistics.median(old)
    return max(new)[1] >= max(usual * 1.5, usual + 30)


def videos(results, target):
    """What of a tracker's answer is this show or film: no soundtracks, manga or artbooks. -> [title]"""
    return [r["title"] for r in results or [] if r.get("title")
            and not any(_NO_VIDEO.search(c.get("name") or "") for c in r.get("categories") or [])
            and (audit.release_title_score(r["title"], target) or 0) >= 0.5]


def wake(keys, labels=()):
    """These items are due now, unless something was sent for them in the last three days. -> how many"""
    n, sent = 0, int(time.time()) - 3 * 86400
    with db.db_conn() as c:
        for k in keys:
            n += c.execute("UPDATE hunt_log SET last_hunt=0, misses=0 WHERE item_key=? AND COALESCE(pushed_at,0)<?", (k, sent)).rowcount
        for t in labels:
            n += c.execute("UPDATE hunt_log SET last_hunt=0, misses=0 WHERE substr(item_key,1,11)='sonarr:ova:' AND substr(label,1,?)=? AND COALESCE(pushed_at,0)<?",
                           (len(t), t, sent)).rowcount
    return n


def _gaps(now):
    """Every show and film with something missing, the most episodes first. -> [(key, target, hunt keys, label starts)]"""
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 14 * 86400))
    shows, out = {}, []
    for kind, ep in hunter._sonarr_wanted():
        if kind == "missing" and ep.get("monitored") and (ep.get("airDateUtc") or "9") < old:
            shows.setdefault(int(ep["seriesId"]), []).append(ep)
    for sid, eps in sorted(shows.items(), key=lambda x: (-sum(bool(e.get("seasonNumber")) for e in x[1]), -len(x[1]))):
        ser = eps[0].get("series") or {}
        target = {"title": ser.get("title") or "", "alt_titles": [a.get("title") for a in ser.get("alternateTitles") or []], "tvdb_id": ser.get("tvdbId")}
        out.append((f"s{sid}", target, [f"sonarr:direct:{sid}"] + [f"sonarr:ep:{int(e['id'])}" for e in eps]
                    + sorted({f"sonarr:fill:{sid}:{int(e['seasonNumber'])}" for e in eps if e.get("seasonNumber")}), [f"{target['title']}: "]))
    if config.ANIME_RADARR_URL:
        for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=60) or []:
            if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable"):
                out.append((f"m{m['id']}", {"title": m.get("title") or "", "alt_titles": [a.get("title") for a in m.get("alternateTitles") or []]},
                            [f"radarr:movie:{int(m['id'])}"], []))
    return out


def run(now, minutes=MINUTES):
    """-> {"open": [tracker], "asked", "found": [titles], "woken"}"""
    res = {"open": [], "asked": 0, "found": [], "woken": 0, "left": 0}
    try:
        state = json.loads(db.get_setting(STATE, "") or "{}")
    except ValueError:
        state = {}
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    end, gaps, keep = time.time() + minutes * 60, None, {}
    for iid, name in limited():
        if not opened(_prowlarr(f"/api/v1/history/indexer?indexerId={iid}&limit=20000", 120), iso(now), iso(now - 86400)):
            # after a day the opening itself counts as usual: it stays on record for two weeks, so nothing is asked twice
            if (state.get(str(iid)) or {}).get("since", 0) > now - 14 * 86400 and not (state.get(str(iid)) or {}).get("left"):
                keep[str(iid)] = state[str(iid)]
                continue
            if not (state.get(str(iid)) or {}).get("left"):
                continue
        s = state.get(str(iid)) or {"since": int(now), "asked": []}
        keep[str(iid)] = s
        res["open"].append(name)
        gaps = _gaps(now) if gaps is None else gaps
        asked, todo = set(s["asked"]), []
        for g in gaps:
            if g[0] not in asked:
                todo.append(g)
        fails = 0
        for i, (key, target, keys, labels) in enumerate(todo):
            if time.time() > end or fails >= 3:
                todo = todo[i:]
                break
            q = urllib.parse.urlencode([("query", re.sub(r"\s*\([^)]*\)\s*$", "", target["title"])[:60]), ("type", "search"), ("limit", 100), ("indexerIds", iid)])
            try:
                got = videos(_prowlarr(f"/api/v1/search?{q}"), target)
                fails = 0
            except Exception:
                fails += 1
                continue
            asked.add(key)
            res["asked"] += 1
            if got:
                res["woken"] += wake(keys, labels)
                res["found"].append(f"{target['title']}: {len(got)}")
        else:
            todo = []
        s["asked"], s["left"] = sorted(asked), len(todo)
        res["left"] += len(todo)
        config.diag_log("HUNT", f"{name} is freeleech: asked for {res['asked']} show(s) and film(s) with something missing, it has {len(res['found'])} of them; {res['left']} left to ask")
    db.set_setting(STATE, json.dumps(keep))
    return res
