"""Japanese audio needs subtitles.

After a Release Hunter download is imported: does the file have a subtitle track, a subtitle file beside it, or English
text burned into the picture? If it has none of them, and no English audio, it is a raw: the file goes, its release set
is remembered (hunter.learn_raw) and the episode is searched again. Your own files are never touched.

Sonarr's 'subtitles' field can't answer this: it is empty for tracks without a language tag (One Outs has a full ASS
track). ffprobe reads the tracks; ffmpeg and tesseract read the picture."""
import json
import os
import re
import shutil
import subprocess
import time

from . import arrs, config, db, http_pool

SUB_FILES = (".ass", ".srt", ".ssa", ".sub", ".idx", ".sup", ".vtt")
MIN_MINUTES = 12          # shorter files (music videos, silent shorts) may have nothing to translate
SPOTS = 5                 # places in the file looked at, one minute each
EVERY = 7                 # seconds between frames
PER_RUN = 12
WINDOW_DAYS = 7
_COMMON = set("the you your that this what with have are was for not but they him her his she who how why when where will "
              "can can't don't didn't it's i'm i'll you're that's let's there here just like know want about from been did does "
              "get got going come please yes well right now then all one out our too very back must should could would if is it "
              "to of in on me my we he be do so no at as or an up us am by".split())


def tools():
    return all(shutil.which(x) for x in ("ffmpeg", "ffprobe", "tesseract"))


def tracks(path):
    """-> (has a subtitle track, audio languages, minutes). A track counts unless its own label says it is another
    language: a French or Portuguese one is no help."""
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_tags=language,title:format=duration", "-of", "json", path],
                       capture_output=True, timeout=120)
    d = json.loads(p.stdout or b"{}")
    st = d.get("streams") or []
    if not any(s.get("codec_type") == "video" for s in st):
        raise RuntimeError("no video track could be read")
    return (any(readable(s.get("tags") or {}) for s in st if s.get("codec_type") == "subtitle"),
            [str((s.get("tags") or {}).get("language") or "und").lower() for s in st if s.get("codec_type") == "audio"],
            float((d.get("format") or {}).get("duration") or 0) / 60)


def readable(tags):
    """A subtitle track you can read: tagged English, named English, or not saying. -> bool"""
    lang, name = str(tags.get("language") or "").lower(), str(tags.get("title") or "").lower()
    return lang in ("", "und", "mul", "zxx", "mis", "en", "eng", "enm") or lang.startswith("en-") or "eng" in name


def english_line(text):
    """Text read off one frame is a line of English dialogue, not a sign or noise. -> bool"""
    w = [x.strip("'") for x in re.findall(r"[a-z']+", str(text or "").lower())]
    w = [x for x in w if x]
    common = [x for x in w if x in _COMMON]
    return len(w) >= 3 and any(len(x) >= 3 for x in common) and (len(common) >= 2 or sum(len(x) >= 4 for x in w) >= 2)


def english_text(path):
    """A subtitle track labelled another language whose lines are English all the same: Exiled-Destiny's Dirty Pair calls
    its English track 'jpn'. Text tracks only. -> bool"""
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream=codec_name", "-of", "json", path], capture_output=True, timeout=120)
    for i, s in enumerate(json.loads(p.stdout or b"{}").get("streams") or []):
        if s.get("codec_name") not in ("subrip", "ass", "ssa", "mov_text", "webvtt"):
            continue
        t = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:s:{i}", "-f", "srt", "-"], capture_output=True, timeout=600).stdout.decode("utf-8", "replace")
        if english_lines(t):
            return True
    return False


def english_lines(srt):
    """At least 20 lines of English, and a quarter of everything said. -> bool"""
    said = [re.sub(r"<[^>]+>|\{[^}]*\}", "", b).strip() for b in re.split(r"\n\s*\n", re.sub(r"(?m)^(?:\d+|[\d:,. ]+-->.*)\r?$", "", srt or ""))]
    said = [x for x in said if x]
    n = sum(english_line(x) for x in said)
    return n >= 20 and n >= len(said) / 4


def frames(path, minutes):
    """The lower part of the picture at several places. -> [jpeg bytes]"""
    out = []
    for i in range(SPOTS):
        at = int(minutes * 60 * (0.12 + 0.76 * i / (SPOTS - 1)))
        try:
            p = subprocess.run(["ffmpeg", "-v", "error", "-threads", "2", "-ss", str(at), "-t", "60", "-i", path, "-an", "-sn", "-vf",
                                f"fps=1/{EVERY},scale=1280:-2,crop=iw:ih*0.4:0:ih*0.6", "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                               capture_output=True, timeout=180)
        except subprocess.TimeoutExpired:
            continue
        out += [b"\xff\xd8\xff" + x for x in p.stdout.split(b"\xff\xd8\xff")[1:]]
    return out


def read(jpg):
    p = subprocess.run(["tesseract", "-", "-", "--psm", "11", "-l", "eng"], input=jpg, capture_output=True, timeout=60,
                       env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    return p.stdout.decode("utf-8", "replace")


def check(path, need=2):
    """-> ('yes'|'no'|'unsure', why). 'no' only when enough frames were read and none carried a line of English.
    need: lines that prove subtitles in the picture; more for a release known to have none (credits and signs are read too)."""
    has, audio, minutes = tracks(path)
    if has:
        return "yes", "subtitle track"
    stem = os.path.splitext(os.path.basename(path))[0]
    if any(n.startswith(stem) and n.lower().endswith(SUB_FILES) for n in os.listdir(os.path.dirname(path))):
        return "yes", "subtitle file beside it"
    if any(a.startswith("en") for a in audio):
        return "yes", "English audio"
    if english_text(path):
        return "yes", "English subtitles under another language's label"
    if minutes < MIN_MINUTES:
        return "unsure", "too short to tell"
    fr, hits = frames(path, minutes), 0
    for j in fr:
        hits += english_line(read(j))
        if hits >= need:
            return "yes", "burned into the picture" + (f" ({need} lines read)" if need > 2 else "")
    if hits or len(fr) < 25:
        return "unsure", f"{hits} line(s) in {len(fr)} frames"
    return "no", f"no subtitle track you can read, no English audio, no English text in {len(fr)} frames"


def _raw_set(rel):
    """Three or more episodes of the same release had no subtitles: six of 'Dragon.Ball.Kai.S02...DUAL-RMZ' (Portuguese and
    Japanese) were removed while episode 61 stayed, one stray line of text having been read off it. -> bool"""
    names = sorted(set(arrs.sent_names(rel)))
    with db.db_conn() as c:
        if c.execute(f"SELECT COUNT(DISTINCT item_key) FROM hunt_failed WHERE title IN ({','.join('?' * len(names))})", names).fetchone()[0] >= 3:
            return True
        # episodes sent one by one each have a name of their own ('Eyeshield.21.S01E84...OLYMPUS'): the set counts
        from . import hunter
        fam = {hunter._family(n) for n in names} & hunter.raw_families()
        return bool(fam) and len({r[0] for r in c.execute("SELECT item_key, title FROM hunt_failed") if hunter._family(r[1]) in fam}) >= 3


def _foreign_subs(f):
    """Sonarr's own reading of the file: subtitle tracks, but none English or unnamed, and no English audio. -> bool"""
    mi = f.get("mediaInfo") or {}
    lang = lambda k: [x.strip().lower() for x in str(mi.get(k) or "").split("/") if x.strip()]
    subs = lang("subtitles")
    return bool(subs) and not any(readable({"language": x}) for x in subs) and not any(a.startswith("en") for a in lang("audioLanguages"))


def _nothing_to_read(f):
    """Sonarr's own reading of the file: Japanese (or unnamed) audio and no subtitle track at all: a raw, or lines in the
    picture or beside it. Only a look tells. -> bool"""
    mi = f.get("mediaInfo") or {}
    return bool(mi) and not str(mi.get("subtitles") or "").strip() and "en" not in {x.strip().lower()[:2] for x in str(mi.get("audioLanguages") or "").split("/")}


def _sonarr_own(seen, had):
    """Downloads Sonarr found by itself (a new show's first search: 33 Eyeshield 21 episodes with Portuguese and Spanish
    subtitles only) never were the Hunter's, so nothing looked at them. -> [(arr, file record, item key, release)]"""
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - WINDOW_DAYS * 86400))
    imp = {}
    for x in http_pool.arr_req("sonarr", "GET", f"/api/v3/history/since?date={since}&eventType=downloadFolderImported", timeout=90) or []:
        fid = str((x.get("data") or {}).get("fileId") or "")
        if x.get("eventType") == "downloadFolderImported" and fid.isdigit() and x.get("episodeId"):
            imp[int(fid)] = (int(x["episodeId"]), x.get("sourceTitle") or "", int(x.get("seriesId") or 0))
    # two lines 'read off the picture' of a release known to have none were noise on nine Eyeshield 21 files: once more
    done = lambda fid, rel: ("sonarr", fid) in had or (("sonarr", fid) in seen and not (seen[("sonarr", fid)][1] == "burned into the picture" and _raw_set(rel)))
    out = []
    for sid in sorted({v[2] for k, v in imp.items() if not done(k, v[1])}):
        for f in http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile?seriesId={sid}", timeout=60) or []:
            if int(f["id"]) in imp and (_foreign_subs(f) or _nothing_to_read(f)) and not done(int(f["id"]), imp[int(f["id"])][1]):
                ep, rel, _ = imp[int(f["id"])]
                out.append(("sonarr", f, f"sonarr:ep:{ep}", rel))
    return out


def _recent():
    """Files the Hunter got in the last week that weren't looked at yet. -> [(arr, file record, item key, release)]"""
    since = int(time.time()) - WINDOW_DAYS * 86400
    with db.db_conn() as c:
        rows = [dict(r) for r in c.execute("SELECT item_key, pushed_title, pushed_at FROM hunt_log WHERE pushed_at > ? AND pushed_title IS NOT NULL", (since,))]
        seen = {(r["arr"], r["file_id"]): (r["verdict"], r["why"]) for r in c.execute("SELECT arr, file_id, verdict, why FROM sub_checks")}
    out, had = [], set()
    done = lambda k, rel: k in had or (k in seen and not (seen[k][0] == "unsure" and "frames" in str(seen[k][1]) and _raw_set(rel)))
    for r in rows:
        m = re.match(r"(sonarr:ep|radarr:movie):(\d+)$", r["item_key"])
        if not m:
            continue
        arr = m.group(1).split(":")[0]
        try:
            if arr == "sonarr":
                e = http_pool.arr_req("sonarr", "GET", f"/api/v3/episode/{int(m.group(2))}", timeout=30) or {}
                fid = int(e.get("episodeFileId") or 0)
                if not fid or done((arr, fid), r["pushed_title"]):
                    continue
                f = http_pool.arr_req("sonarr", "GET", f"/api/v3/episodefile/{fid}", timeout=30) or {}
            else:
                f = (http_pool.arr_req("radarr", "GET", f"/api/v3/movie/{int(m.group(2))}", timeout=30) or {}).get("movieFile") or {}
                fid = int(f.get("id") or 0)
                if not fid or done((arr, fid), r["pushed_title"]):
                    continue
        except Exception:
            continue
        had.add((arr, fid))
        if str(f.get("dateAdded") or "") >= time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(int(r["pushed_at"]))):
            out.append((arr, f, r["item_key"], r["pushed_title"]))
    try:
        out += _sonarr_own(seen, had)
    except Exception as ex:
        print(f"[WARN] Subtitle check, Sonarr's own downloads: {str(ex)[:120]}")
    return out


def run():
    """Look at new Hunter downloads. -> (ok, message)"""
    if not tools():
        return True, "Subtitle check: ffmpeg or tesseract isn't in this image"
    from . import audit, hunter
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS sub_checks (arr TEXT, file_id INTEGER, path TEXT, verdict TEXT, why TEXT, at INTEGER, PRIMARY KEY (arr, file_id))")
    n, looked, gone = 0, 0, []
    for arr, f, key, rel in _recent():
        path = f.get("path") or ""
        if not os.path.isfile(path):
            continue
        try:
            v, why = check(path, 4) if _raw_set(rel) else check(path)
        except Exception as ex:
            v, why = "unsure", str(ex)[:120]
        if v == "unsure" and "frames" in why and _raw_set(rel):
            v, why = "no", why + ", and other episodes of this release have no subtitles"
        if arr == "sonarr" and (_foreign_subs(f) or v == "yes"):
            hunter.learn_language(f.get("releaseGroup"), v == "yes")
        n += 1
        looked += why.startswith("no subtitle") or "frames" in why or "picture" in why
        if v == "no" and not audit.users_own_file(arr, f["id"]):
            sent, own = arrs.sent_names(rel)
            names, scene = {sent, own}, f.get("sceneName") or ""
            # the scene name of a release sent under a clean name is that clean name: the set is known by its own
            hunter.learn_raw([own if own != sent else scene or own])
            audit.guard_delete(arr, f["id"])
            audit._record_delete(arr, f["id"], None, "a raw: " + why)
            http_pool.arr_req(arr, "DELETE", f"/api/v3/{'episodefile' if arr == 'sonarr' else 'moviefile'}/{int(f['id'])}", timeout=120)
            with db.db_conn() as c:
                c.executemany("INSERT OR IGNORE INTO hunt_failed VALUES (?,?,?)", [(key, t, int(time.time())) for t in names | ({scene} - {""})])
                c.execute("DELETE FROM hunt_log WHERE item_key=?", (key,))
            gone.append(os.path.basename(path))
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO sub_checks VALUES (?,?,?,?,?,?)", (arr, int(f["id"]), path, v, why, int(time.time())))
        if looked >= PER_RUN:
            break
    msg = f"Subtitle check: {n} new download(s) looked at, {len(gone)} without subtitles removed" + (": " + " | ".join(gone[:5]) if gone else "")
    if gone:
        config.diag_log("SUBS", msg)
    return True, msg


_last = 0.0


def start_if_due():
    """Every half hour, from the queue watcher"""
    global _last
    if time.time() - _last < 1800 or not tools():
        return
    _last = time.time()
    from . import jobs
    jobs.submit("subcheck", "Subtitles in new downloads", run)
