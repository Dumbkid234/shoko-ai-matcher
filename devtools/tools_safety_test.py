"""Safety rules that must never regress: moves, resends, own files, film-vs-series names. No live services needed.
SHOKO_URL=http://x SHOKO_API_KEY=x PYTHONPATH=. python3 devtools/tools_safety_test.py"""
import http.server
import os
import sys
import tempfile
import threading
import time

os.environ.setdefault("SHOKO_URL", "http://x"); os.environ.setdefault("SHOKO_API_KEY", "x")
os.environ["SONARR_URL"], os.environ["SONARR_API_KEY"] = "http://s", "k"
from matcher import config, db
config.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
db.init_db()
from matcher import animedb, audit, dupres, http_pool, hunter, origin

n = fail = 0


def check(name, got, want):
    global n, fail
    n += 1
    if got != want:
        fail += 1
        print("FAIL", name, "got", got, "want", want)


# ---- moves
def tree(**files):
    d = tempfile.mkdtemp()
    for k, v in files.items():
        open(os.path.join(d, k), "w").write(v)
    return d


def look(d):
    return {f: open(os.path.join(d, f)).read() for f in sorted(os.listdir(d)) if os.path.isfile(os.path.join(d, f))}


def move(d, pairs):
    try:
        audit._move_all([(os.path.join(d, a), os.path.join(d, b)) for a, b in pairs], os.path.join(d, "_remap_tmp"))
        return "ok"
    except Exception as e:
        return type(e).__name__


d = tree(a="A", b="B", c="C")
check("swap", (move(d, [("a", "b"), ("b", "a")]), look(d), os.path.exists(d + "/_remap_tmp")), ("ok", {"a": "B", "b": "A", "c": "C"}, False))
d = tree(a="A", c="NEW")
check("never overwrites", (move(d, [("a", "c")]), look(d)), ("RuntimeError", {"a": "A", "c": "NEW"}))
d = tree(a="A", b="B")
check("same name twice", (move(d, [("a", "z"), ("b", "z")]), look(d)), ("RuntimeError", {"a": "A", "b": "B"}))
d = tree(a="A", b="B")
check("missing source", (move(d, [("a", "x"), ("gone", "y"), ("b", "z")]), look(d)), ("FileNotFoundError", {"a": "A", "b": "B"}))
real = os.rename
for stop in range(1, 7):   # every possible point of failure of a 3-file rotation
    d, calls = tree(a="A", b="B", c="C"), [0]

    def flaky(s, t):
        calls[0] += 1
        if calls[0] == stop:
            raise OSError("disk")
        real(s, t)
    os.rename = flaky
    r = move(d, [("a", "b"), ("b", "c"), ("c", "a")])
    os.rename = real
    check(f"rollback at step {stop}", (r, look(d), os.path.exists(d + "/_remap_tmp")), ("OSError", {"a": "A", "b": "B", "c": "C"}, False))

# ---- resends
hits = {"GET": 0, "POST": 0}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _do(self):
        hits[self.command] += 1
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/slow":
            time.sleep(1.2)
        if self.path == "/hop":
            self.send_response(302); self.send_header("Location", f"http://localhost:{port}/seen"); self.send_header("Content-Length", "0"); self.end_headers(); return
        b = ("key" if self.headers.get("X-Api-Key") else "nokey").encode()
        try:
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        except OSError:
            pass
        if self.path == "/drop":
            self.close_connection = True; self.connection.close()
    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"
for m in ("POST", "GET"):
    hits[m] = 0
    try:
        http_pool.http_bytes(m, base + "/slow", body=b"{}" if m == "POST" else None, timeout=0.4); r = "ok"
    except Exception as e:
        r = type(e).__name__
    time.sleep(1.2)
    check(f"timed-out {m} sent once", (r, hits[m]), ("TimeoutError", 1))
http_pool.http_bytes("GET", base + "/drop", timeout=3)
time.sleep(0.1)
hits["POST"] = 0
check("stale socket: POST still goes through", (http_pool.http_bytes("POST", base + "/x", body=b"{}", timeout=3), hits["POST"]), (b"nokey", 1))
check("key stays home", http_pool.http_bytes("GET", base + "/hop", headers={"X-Api-Key": "k"}, timeout=3), b"nokey")
check("key sent", http_pool.http_bytes("GET", base + "/x", headers={"X-Api-Key": "k"}, timeout=3), b"key")

# ---- whose file is it
HIST = {1: [{"eventType": "downloadFolderImported", "data": {"importedPath": "/anime/S/1.mkv", "droppedPath": "/downloads/x/1.mkv"}}],
        2: [{"eventType": "downloadFolderImported", "data": {"importedPath": "/anime/S/2.mkv", "droppedPath": "/anime/[me] pack/2.mkv"}}], 3: [], 5: []}


def fake(arr, method, path, *a, **k):
    if "rootfolder" in path:
        return [{"path": "/anime"}]
    if "/episodefile/" in path:
        i = int(path.rsplit("/", 1)[1])
        if i == 4:
            raise RuntimeError("HTTP 500")
        return {"id": i, "seriesId": i, "path": f"/anime/S/{i}.mkv"}
    if "/history/series" in path:
        return HIST[int(path.split("seriesId=")[1].split("&")[0])]
    raise AssertionError(method + path)


http_pool.arr_req = fake
origin._put("sonarr", 5, 5, "5.mkv", {"download_id": "abc", "dropped_path": "/downloads/y/5.mkv"}, "remap")
for i, want in ((1, False), (2, True), (3, True), (4, True), (5, False)):
    check(f"own file {i}", audit.users_own_file("sonarr", i), want)
gone = []


def fail_lookup(arr, method, path, *a, **k):
    if method == "DELETE":
        gone.append(path)
    if "/api/v3/episode?" in path:
        raise RuntimeError("HTTP 500")
    return fake(arr, method, path) if method == "GET" else {}


http_pool.arr_req = fail_lookup
try:
    audit.delete_arr_bad_file("sonarr", 1, trigger_search=True); r = "deleted"
except RuntimeError:
    r = "refused"
check("no delete without its episode", (r, gone), ("refused", []))

# ---- a special filed under its neighbour (One-Punch Man S00E01 held S00E02's episode)
from matcher import clients
EPS = [{"seasonNumber": 0, "episodeNumber": 1, "title": "Road to Hero", "airDate": "2015-12-04"},
       {"seasonNumber": 0, "episodeNumber": 2, "title": "The Shadow That Snuck Up Too Close", "airDate": "2015-12-24"}]


class Idx:
    sonarr_ep_cache = {7: {"all_eps": EPS}}
    slot = EPS[0]

    def lookup(self, *a):
        e = self.slot
        return {"arr": "sonarr", "media_type": "tv", "title": "One-Punch Man", "arr_file_id": 9, "sonarr_series_id": 7, "tvdb_id": 1,
                "episodes": [{"season": 0, "episode": e["episodeNumber"], "absolute": 19, "title": e["title"], "air_date": e["airDate"]}]}
    find_matching_sonarr_slot = clients.ArrIndex.find_matching_sonarr_slot
    _ep_lock = threading.Lock()


class Maps:
    def resolve_anidb_to_tvdb(self, *a, **k):
        return []

    def anidb_matches_external(self, *a, **k):
        return True


clients.shoko_list_episodes = lambda sid, **k: [{"episode_id": 5, "type": "Special", "number": 1, "title": EPS[1]["title"], "air_date": "2015-12-24", "duration_min": 12}]
clients.sonarr_series_orders = lambda: {}
SF = {"ID": 3, "SeriesIDs": [{"SeriesID": {"ID": 4, "AniDB": 11123, "TMDB": {}}, "EpisodeIDs": [{"ID": 5, "Source": "AniDB"}]}]}
for slot, want in ((EPS[0], "blatant"), (EPS[1], None)):
    Idx.slot = slot
    h = audit._audit_one_shoko_loc(SF, "/x/a.mkv", [], Idx(), Maps(), clients.ScanCache(), set())
    check("neighbouring special " + slot["title"], h and h["severity"], want)
    if h:
        check("belongs in S00E02", "Actually belongs in Sonarr S00E02" in h["reason"], True)

audit._title_df = lambda: {"summer": 9, "movie": 50, "ova": 50}
# ---- the film, not the series of the same name
TV = {"future boy conan": [("TV", 1978)], "nadia the secret of blue water": [("TV", 1990), ("MOVIE", 1991)], "sand land": [("MOVIE", 2023)],
      "slam dunk": [("TV", 1993)]}
from matcher import parser
animedb.lookup_title = lambda t, limit=8: [{"type": a, "year": y} for a, y in TV.get(parser.norm_title(t), [])]
for rel, title, year, want in (
        ("Future Boy Conan [neo1024] [DVD h264]", "Future Boy Conan", 1979, False),
        ("[Grp] Future.Boy.Conan.1080p.BluRay.x264", "Future Boy Conan", 1979, False),
        ("Future Boy Conan (1979) [BD 1080p]", "Future Boy Conan", 1979, True),
        ("Future Boy Conan The Movie [BD 1080p]", "Future Boy Conan", 1979, True),
        ("Nadia The secret of Blue Water (1990)", "Nadia: The Secret of Blue Water - The Motion Picture", 1991, False),
        ("Nadia The Secret of Blue Water - The Motion Picture [DVD]", "Nadia: The Secret of Blue Water - The Motion Picture", 1991, True),
        ("Sand Land 2023 1080p WEB-DL", "Sand Land", 2023, True),
        ("Silent Möbius / Silent Moebius Movies [OnDeed] R2 DVDrip (10-bit)", "Silent Möbius 2", 1992, False),
        ("City Hunter the Movie Angel Dust 2023 MULTi 1080p WEB H265-FW", "City Hunter the Movie: Angel Dust", 2023, False),   # French
        ("City Hunter the Movie Angel Dust 2023 1080p BluRay Dual Audio", "City Hunter the Movie: Angel Dust", 2023, True)):
    check(rel, hunter._film_release_ok(rel, {"title": title, "year": year}, [title]), want)
for rel, title, alts, want in (
        ("The.Tunnel.to.Summer.the.Exit.of.Goodbyes.2022", "The Summer", ["That Summer"], False),
        ("The Summer 2023 1080p WEB-DL", "The Summer", [], True),
        ("Shakugan no Shana ALL SPECIAL SHORTS", "Shakugan no Shana: The Movie", [], False),
        ("Shakugan.no.Shana.The.Movie.2007.1080p.BluRay.x264", "Shakugan no Shana: The Movie", [], True),
        ("[Tamaya] Munto OVAs", "Munto 2: Beyond the Walls of Time", [], False),
        ("[WonderhoyRips] Made in Abyss - Awakening Mystery (2026) [1080p HDCAM V1][AVC]", "Made in Abyss: Mezameru Shinpi", [], False),
        ("[Orphan] B.B. Fish (LD)", "Blue Butterfly Fish", ["B.B. Fish"], True),
        ("[Orphan] Mother - Saigo no Shoujo Eve (VHS)", "The E.Y.E.S. of Mars", ["Mother: Saigo no Shojo Eve"], True),
        ("[Trix] Urusei Yatsura: The Obstacle Course Swim Meet (2008) (BD 1080p AV1) - Shougaibutsu Suieitaikai OVA", "Urusei Yatsura: The Obstacle Course Swim Meet", [], True),
        ("City Hunter Movie / Tenshi no Namida | City Hunter the Movie: Angel Dust [BD]", "City Hunter the Movie: Angel Dust", [], True)):
    check(rel[:60], hunter._film_release_ok(rel, {"title": title, "year": 2000}, [title] + alts), want)

CN = {"title": "Future Boy Conan", "year": 1979}
check("year put in by the search", hunter._own_search_ok("Future Boy Conan 1979 [Mirai Shounen Conan] (BDRip 1440x1080p x265 HEVC FLAC)[sxales]", CN, ["Future Boy Conan"]), False)
check("the film in the own search", hunter._own_search_ok("Future Boy Conan The Movie 1979 [BD 1080p]", CN, ["Future Boy Conan"]), True)
check("an ordinary film", hunter._own_search_ok("[Anon] Puella Magi Madoka Magica Concept Movie 2015 [720p]", {"title": "Puella Magi Madoka Magica: Concept Movie", "year": 2015}, ["Puella Magi Madoka Magica: Concept Movie"]), True)
TF = ["Tenchi Forever!", "Tenchi Muyo in Love 2 - Distant Memories", "Tenchi Muyo in Love - Movie II", "Tenchi Muyo! - The Movie 3 - In Love 2"]
check("first film for the third", hunter._movie_title_ok("[Exiled-Destiny] Tenchi Muyo! In Love Movie 1", {"year": 1999}, TF), 0.0)
check("third film", hunter._movie_title_ok("Tenchi Forever! Movie 3 (1999)", {"year": 1999}, TF) > 0, True)
check("french subs", [hunter._foreign_only(x) for x in ("First.Touch.2021.SUBFRENCH.1080p.CR.WEB-DL", "First.Touch.2021.1080p.CR.WEB-DL")], [True, False])

# ---- what Radarr is sent, and one error not ending the run
sent = []
http_pool.arr_req = lambda a, m, p, payload=None, **k: sent.append(payload) or [{"rejected": False}]
hunter._arr_indexer = lambda *a: ("x", 1)
hunter._push("radarr", {"title": "F", "downloadUrl": "u"}, {"tmdbId": 5, "imdbId": "tt0086544"})
hunter._push("radarr", {"title": "F", "downloadUrl": "u"}, {"tmdbId": 5, "imdbId": ""})
check("imdb id is a number", [x.get("imdbId") for x in sent], [86544, None])


def refuse(*a, **k):
    raise RuntimeError("HTTP 400 on x")


http_pool.arr_req = refuse
check("a refused push is not fatal", hunter._push("radarr", {"title": "F"}, {})[0], False)

# ---- remakes and arcs
DB = {"saint seiya knights of the zodiac": [{"title": "Saint Seiya", "type": "TV", "year": 1986, "episodes": 114}, {"title": "Saint Seiya: Knights of the Zodiac", "type": "ONA", "year": 2019, "episodes": 6}],
      "saint seiya": [{"title": "Saint Seiya", "type": "TV", "year": 1986, "episodes": 114}],
      "kimetsu no yaiba hashira geiko hen": [{"title": "Kimetsu no Yaiba: Hashira Geiko-hen", "type": "TV", "year": 2024, "episodes": 8}]}
animedb.lookup_title = lambda t, limit=8: DB.get(parser.norm_title(t), [])
OLD, NEW = {"title": "Saint Seiya", "year": 1986}, {"title": "Saint Seiya: Knights of the Zodiac", "year": 2019}
R1 = "Saint Seiya - S03E01 - 1080p CR WEB-DL AAC2.0 H 264-VARYG (Saint Seiya: Knights of the Zodiac, Dual-Audio, Multi-Subs)"
check("remake in brackets", hunter._bracket_names_another(R1, OLD, {1988}), True)
check("remake for the remake", hunter._bracket_names_another(R1, NEW, {2024}), False)
check("own name in brackets", hunter._bracket_names_another("Saint Seiya S03E05 1080p (Saint Seiya, Multi-Subs)", OLD, {1988}), False)
check("tags in brackets", hunter._bracket_names_another("Saint Seiya S03 (BD 1080p HEVC FLAC) (Dual Audio)", OLD, {1988}), False)
FILM = {"title": "Kimetsu no Yaiba: Hashira Geiko-hen", "runtime": 103}
for rel, want in (("Kimetsu.no.Yaiba.-.Hashira.Geiko.Hen.[TV-4].[2024].[WEBRip].[1080p].[RUS.+.JAP]-xpost", False),
                  ("[DB] Kimetsu no Yaiba: Hashira Geiko-hen | Demon Slayer: Kimetsu no Yaiba Hashira Training Arc [Dual Audio 10bit BD1080p]", False),
                  ("Kimetsu no Yaiba Hashira Geiko-hen Compilation Movie [1080p]", True)):
    check(rel[:60], hunter._special_match(rel, FILM, False), want)
check("short special unaffected", hunter._special_match("Kimetsu no Yaiba Hashira Geiko-hen [1080p]", dict(FILM, runtime=24), False), True)

# ---- posters: one picture per season
from matcher import posters
check("poster shapes", [posters._poster_shaped(*x) for x in ((600, 600), (1000, 1500), (930, 1200), (1200, 600), (None, 5))], [False, True, True, False, False])
posters._ensure_tables()
import json
with db.db_conn() as c:
    for sid, st, d in ((1, "applied", {"applied": {"probe": "art-A"}}), (2, "candidate", {"ref": {"probe": "small-B"}, "best": {"alt": True, "probe": "art-C"}}), (3, "none", {"ref": {"probe": "small-D"}})):
        c.execute("INSERT INTO poster_upgrades (series_id, name, status, detail_json) VALUES (?,?,?,?)", (sid, f"S{sid}", st, json.dumps(d)))
posters._sig = lambda u: u
posters.imgsig.compare = lambda a, b: (1.0 if a.split("-")[1] == b.split("-")[1] else 0.2, {"luma": 0.2, "trim": 0.3})
sh = posters._shown_by([1, 2, 3])
check("same picture as a season's poster", posters._repeats("new-A", sh), "the poster of 'S1'")
check("same picture as a season's suggestion", posters._repeats("new-C", sh), "the suggestion of 'S2'")
check("a season's small poster counts too", posters._repeats("new-D", sh), "the poster of 'S3'")
check("own picture", posters._repeats("new-E", sh), "")
check("suggestions don't block an apply", posters._repeats("new-C", posters._shown_by([1, 2, 3], pending=False)), "")
print(f"{n} cases, failures: {fail}")
sys.exit(bool(fail))
