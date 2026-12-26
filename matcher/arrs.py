"""The few things many parts of the app ask of Sonarr and Radarr, written once."""
import re
import time

from . import db, http_pool

_VIDEO_END = re.compile(r"[\s._]+(?:mkv|mp4|avi|ogm)$", re.I)


def monitor(episode_ids, on):
    """Turn Sonarr episodes on or off"""
    ids = [int(i) for i in episode_ids]
    if ids:
        http_pool.arr_req("sonarr", "PUT", "/api/v3/episode/monitor", payload={"episodeIds": ids, "monitored": bool(on)}, timeout=60)
        if not on:
            _stays_off(ids)


def _stays_off(ids):
    """The specials step turns each wanted special on once. One turned off here before that (Macross 7 S00E21, the film you
    have as Macross Frontier S00E29) counts as done, or it is turned on, downloaded and removed as a duplicate again"""
    now = int(time.time())
    try:
        with db.db_conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS specials_log (episode_id INTEGER PRIMARY KEY, series_id INTEGER, label TEXT, "
                      "monitored_at INTEGER, searched_at INTEGER, note TEXT)")
            c.executemany("INSERT OR IGNORE INTO specials_log (episode_id, monitored_at, searched_at, note) VALUES (?,?,?,'turned off')", [(i, now, now) for i in ids])
    except Exception as ex:
        print(f"[WARN] Specials turned off were not written down: {str(ex)[:120]}")


def manual_import(arr, files, mode="auto"):
    """Import exactly these files to exactly these episodes or films"""
    return http_pool.arr_req(arr, "POST", "/api/v3/command", payload={"name": "ManualImport", "importMode": mode, "files": files}, timeout=120)


def pushed_as(sent, original):
    """How a sent release is written down: the name it was sent under, and its own when that is another"""
    return sent if sent == original else f"{sent}  (released as: {original})"


def sent_names(pushed):
    """-> (the name it was sent under, its own name)"""
    sent, _, rest = str(pushed or "").partition("  (released as: ")
    return sent, (rest[:-1] if rest.endswith(")") else rest) or sent


def bare_release(t):
    """A release name without the file ending some indexers add: '... x264 FLAC] mkv' is '... x264 FLAC].mkv'"""
    return _VIDEO_END.sub("", str(t or "").strip())
