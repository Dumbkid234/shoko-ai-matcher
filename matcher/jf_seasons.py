"""Jellyfin seasons that carry another season's name and poster. Shokofin shows a group as one show with numbered seasons; when a
film or OVA is added in the middle, everything after it moves up a number, but Jellyfin keeps the old name and poster on each
number: Naruto had 'Movie 6' six times, on seasons holding six different films. Such seasons are read in again."""
import collections
import re
import time

from . import config, db, http_pool, posters

MAX_PER_RUN = 300
TRIES = 3            # a season still wrong after this many attempts is left alone for a week
_FILE = re.compile(r"\[Shoko Series=(\d+)\] \[Shoko File")


def stale(seasons, episodes):
    """-> [(season id, show, number, the entry it holds)] for seasons labelled as another entry than the one most of their files are"""
    held = collections.defaultdict(collections.Counter)
    for e in episodes:
        m = _FILE.search(e.get("Path") or "")
        if m and e.get("SeasonId"):
            held[e["SeasonId"]][m.group(1)] += 1
    out = []
    for s in seasons:
        label = str((s.get("ProviderIds") or {}).get("Shoko Series") or "")
        if not label or not s.get("IndexNumber") or s["Id"] not in held:
            continue
        top = held[s["Id"]].most_common(1)[0][0]
        if top not in label.split(","):
            out.append((s["Id"], s.get("SeriesName") or "?", int(s["IndexNumber"]), int(top)))
    return out


def run():
    """-> (ok, message)"""
    if not posters._jf_enabled():
        return True, "Jellyfin seasons: no Jellyfin address or key set"
    get = lambda kind, fields: (http_pool.http_json("GET", f"{config.JELLYFIN_URL}/Items?Recursive=true&IncludeItemTypes={kind}&Fields={fields}"
                                                    "&EnableImages=false&EnableUserData=false", headers=posters._jf_headers(), timeout=180) or {}).get("Items") or []
    found, now = stale(get("Season", "ProviderIds"), get("Episode", "Path")), int(time.time())
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS jf_season_fix (id TEXT PRIMARY KEY, entry INTEGER, tries INTEGER, at INTEGER)")
        c.execute("DELETE FROM jf_season_fix WHERE at < ?", (now - 7 * 86400,))
        tried = {r["id"]: (r["entry"], r["tries"]) for r in c.execute("SELECT * FROM jf_season_fix")}
    todo = [f for f in found if not (tried.get(f[0], (0, 0))[0] == f[3] and tried[f[0]][1] >= TRIES)][:MAX_PER_RUN]
    if not todo:
        return True, "Jellyfin seasons: every season has its own name and poster" if not found else f"Jellyfin seasons: {len(found)} still mislabelled after {TRIES} tries"
    posters._clear_shokofin_cache()
    for sid, _, _, entry in todo:
        http_pool.http_bytes("POST", f"{config.JELLYFIN_URL}/Items/{sid}/Refresh?Recursive=false&MetadataRefreshMode=FullRefresh&ImageRefreshMode=FullRefresh"
                             "&ReplaceAllMetadata=true&ReplaceAllImages=true", headers=posters._jf_headers(), timeout=30)
        n = tried[sid][1] + 1 if tried.get(sid, (0, 0))[0] == entry else 1
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO jf_season_fix VALUES (?,?,?,?)", (sid, entry, n, now))
    posters._jf_map["at"] = 0   # whose season is whose has changed
    msg = f"Jellyfin seasons: {len(todo)} season(s) of {len({f[1] for f in todo})} show(s) had another season's name and poster; read in again"
    config.diag_log("JELLYFIN", msg)
    return True, msg
