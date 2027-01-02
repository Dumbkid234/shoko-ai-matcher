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
check("chinese web", [hunter._foreign_only(x) for x in ("Mermaid.Melody.Pichi.Pichi.Pitch.S01.2003.2160p.IQ.WEB-DL.DDP2.0.H.265-HDSWEB", "GTO.S00E05.1080p.AMZN.WEB-DL.DDP2.0.H.264-CHDWEB", "Rock Lee S01E37 Guy-sensei is the New Hokage! IQ 200 1080p WEB-DL-Kitsune", "Mermaid Melody Pichi Pichi Pitch 53-65 - [1080p WEB-DL AAC 2.0 x264]", "Show.S01.1080p.IQ.WEB-DL.MULTI.SUBS-Grp")], [True, True, False, True, False])
check("fan dubs", [hunter._foreign_only(x) for x in ("Mermaid Melody 01 - The Lost Pearl (English Fandub)", "Show S01 AI-Dub 1080p", "Mermaid Melody Pichi Pichi Pitch Pure 1-13 - [1080p WEB-DL AAC 2.0 x264]", "[WSRN-Licca] Mermaid Melody Pichi Pichi Pitch Pure S01 [DVD H264 Hi10P 640x480]", "Show S01 1080p WEB-DL AAC 2.0 x264 Dubbed")], [True, True, True, False, False])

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

# ---- specials: descriptions, live action, films under the show's name
def sp(i, title, overview="", runtime=25, date="2023-03-18"):
    return {"id": i, "title": title, "overview": overview, "runtime": runtime, "airDate": date, "seasonNumber": 0, "episodeNumber": i}


SHOW = {"id": 1, "title": "Fullmetal Alchemist"}
CAST = sp(13, "The Transmutation of A Phenomenon", "Interviews with the english cast", 31)
STORY = sp(3, "New Order", "An alternate ending, first performed in 2006 by the voice actors.")
PLAIN = sp(4, "Reflections", "A recap of the series.")
with db.db_conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS specials_judged (episode_id INTEGER PRIMARY KEY, series_id INTEGER, label TEXT, verdict TEXT, ts INTEGER)")
    c.executemany("INSERT INTO specials_judged VALUES (?,1,'',?,0)", [(13, "keep"), (4, "keep")])   # an older version's table
check("keep from the title alone is judged again", hunter._judged(CAST), None)
check("no hint: the old verdict stands", hunter._judged(PLAIN), "keep")
hunter._real_short_ova = lambda e, s: False
hunter.http_pool.http_json = lambda *a, **k: {"message": {"content": '{"13": "skip", "3": "keep"}'}}
hunter.judge_short_specials(SHOW, [CAST, STORY])
check("judged by description", (hunter._judged(CAST), hunter._judged(STORY)), ("skip", "keep"))
check("cast show not wanted", (hunter._special_wanted(CAST, "2026-01-01", SHOW), hunter._never_wanted(CAST, SHOW)), (False, True))
hunter._real_short_ova = lambda e, s: True
check("not even with its own AniDB entry", hunter._special_wanted(CAST, "2026-01-01", SHOW), False)
check("a story stays", hunter._never_wanted(STORY, SHOW), False)
check("live action by description", hunter._never_wanted(sp(12, "Fullmetal Alchemist", "(Live Action) Two brothers go on a quest", 135, "2017-12-01"), SHOW), True)
animedb.lookup_title = lambda q, limit=1: []
animedb.tmdb_live_action = lambda q, y: True
for i, kind in ((15, "live"), (16, "animated"), (17, "?")):
    hunter.http_pool.http_json = lambda *a, _k=kind, **k: {"message": {"content": '{"kind": "%s"}' % _k}}
    check("TMDB says live action, the model says " + kind, hunter._never_wanted(sp(i, "A Film", "A war.", 96, "1983-12-28"), SHOW), kind == "live")
check("a newer film: TMDB is enough", hunter._never_wanted(sp(18, "The Revenge of Scar", "A figure targets State Alchemists.", 125, "2022-05-20"), SHOW), True)
hunter._radarr_names = lambda: [("Dragon Ball Z: Resurrection 'F'", ["Dragon Ball Z: Resurrection 'F'"])]
check("film under the show's name", hunter._special_in_radarr({"title": "Resurrection 'F'"}, "Dragon Ball Z"), "Dragon Ball Z: Resurrection 'F'")
check("another film", hunter._special_in_radarr({"title": "Battle of Gods"}, "Dragon Ball Z"), None)

# ---- AniDB's unnamed special: same day and length
from matcher import clients, engine
EP = {"episode_id": 7, "type": "Special", "number": 1, "title": "Episode S1", "air_date": "2022-01-07", "duration_min": 50.0, "has_file": False, "file_count": 0}
HINT = {"arr": "sonarr", "tvdb_id": 1, "episodes": [{"season": 0, "episode": 10, "title": "Battle Digest", "air_date": "2022-01-07"}]}


class NoMap:
    def resolve_episode(self, **k):
        return []


def unnamed(minutes, *eps):
    clients.shoko_list_episodes = lambda sid, ep_type=None, cache=None, **k: list(eps)
    m, _ = engine.try_deterministic_match(HINT, [{"series_id": 1, "name": "Initial D: Legend"}], "Initial D - S00E10 - Battle Digest.mkv", NoMap(), mi={"duration_min": minutes})
    return m and (m["episode_ids"], m["confidence"] < 98)


check("unnamed special", unnamed(47.5, EP), ([7], False))
check("another length", unnamed(24.0, EP), None)
check("another day", unnamed(47.5, dict(EP, air_date="2022-02-07")), None)
check("two of them", unnamed(47.5, EP, dict(EP, episode_id=8, number=2)), None)
check("a named one", unnamed(47.5, dict(EP, title="Making-of")), None)

# ---- adopting hand-added files: the slot has to be proven
from matcher import adopt


def slot(name, metas, minutes, show, *eps):
    r = adopt._slot_by_evidence(name, metas, minutes, show, [dict(zip(("id", "seasonNumber", "episodeNumber", "title", "airDate", "runtime"), (i,) + e)) for i, e in enumerate(eps, 1)])
    return r and [e["id"] for e in r]


HC = [(0, 1, "Chapter L: Facing the Legend", "2005-12-23", 22), (0, 2, "Chapter F: You Are The Fashion King", "2006-02-24", 23)]
check("title start", slot("[EJF] Honey and Clover - 18.5 [DVD].mkv", [("Special", 2, "Chapter F", "2006-02-24")], 22.6, "Honey and Clover", *HC), [2])
SG = [(0, 24, "C.E. 73: Stargazer - Stage 1", "2006-07-14", 50), (0, 25, "C.E. 73: Stargazer - Stage 2", "2006-08-21", 25), (0, 26, "C.E. 73: Stargazer - Stage 3", "2006-09-29", 25)]
check("three in one file", slot("[h] Mobile Suit Gundam SEED C.E. 73 Stargazer S01E01-E03 [BD].mkv", [("Episode", i, f"STAGE-{i}", "2006-07-14") for i in (1, 2, 3)], 50, "Mobile Suit Gundam SEED", *SG), [1, 2, 3])
ZZ = [(0, 1, "Gundam Frag - Gundam Team", "2009-09-25", 4), (0, 2, "Gundam Frag - ZZ G", "2009-11-25", 5)]
check("own number and date", slot("[h] Mobile Suit Gundam ZZ S00E02 [BD].mkv", [("Special", 2, "Gundam Frag 2", "2009-11-25")], 5.2, "Mobile Suit Gundam ZZ", *ZZ), [2])
check("own number, similar title", slot("[h] Mobile Suit Gundam-san S00E01 [BD].mkv", [("Special", 14, "Solomon Holiday (Part 1)", "2014-12-17")], 4.5, "Mobile Suit Gundam-san", (0, 1, "Solomon's Holiday (Prequel)", "2016-04-20", 2)), [1])
check("own number, nothing agrees", slot("[h] Show S00E02 [BD].mkv", [("Special", 9, "Something", "2001-01-01")], 90, "Show", *ZZ), None)
SE = [(0, 3, "Special Edition I: The Shattered World", "2006-05-02", 25), (0, 4, "Special Edition II: Their Respective Swords", "2006-08-25", 25)]
SD = "Mobile Suit Gundam SEED Destiny"
check("special edition by date and words", slot(f"[h] {SD} Special Edition I - The Broken World (2006) [BD].mkv", [("Episode", 1, "TV Special", "2006-05-02")], 92, SD, *SE), [1])
check("special edition by words and number", slot(f"[h] {SD} Special Edition II - Respective Swords (2006) [BD].mkv", [("Episode", 1, "TV Special", "2006-07-27")], 92, SD, *SE), [2])
check("another edition", slot(f"[h] {SD} Special Edition IV - The Cost of Freedom [BD].mkv", [("Episode", 1, "TV Special", "2007-01-08")], 92, SD, *SE), None)
check("file's own title", slot("[AT] Pokemon Chronicles - 019 - Of Meowth And Pokemon.mkv", [("Other", 1, "Episodes 8a and 6b", "2005-09-14")], 20, "Pokémon Chronicles", (1, 19, "Of Meowth and Pokémon", "2005-09-14", 25)), [1])
check("opening", slot("[smol] Show - NCED 01 (BD).mkv", [("Credits", 1, "Chapter L", "2005-12-23")], 1.5, "Show", *HC), None)
check("same day, another length", slot("[X] Show - Extra.mkv", [("Special", 3, "Extra", "2005-12-23")], 3, "Show", *HC), None)
SHOWS = [{"title": "Mobile Suit Gundam", "tmdbId": 1}, {"title": "Mobile Suit Gundam ZZ", "tmdbId": 0}, {"title": "Mobile Suit Zeta Gundam", "tmdbId": 13674}]
from matcher import seadex_upgrade as _su
_ay = [{"messages": []}, {"messages": ["Not a Custom Format upgrade for existing episode file(s). New: [] (0) do not improve on Existing: [10bit, Anime BD Tier 06] (900)"]}]
check("upgrade held for its score", [_su.score_only(_ay, "TTGA"), _su.score_only(_ay, None), _su.score_only(_ay + [{"messages": ["Sample"]}], "TTGA"), _su.score_only([{"messages": ["Sample"]}], "TTGA")], [True, False, True, False])
from matcher import groups as _gr
_gl = _gr.Library.__new__(_gr.Library)
_gl.series = {i: {"id": i, "name": n, "aid": i} for i, n in enumerate(("Macross Frontier", "Macross \u0394", "Macross 7", "Macross Delta the Movie: Absolute Live!!!!!!", "Macross Frontier: The Wings of Goodbye", "Naruto", "Boruto: Naruto Next Generations", "The Last: Naruto the Movie", "Macross FB7: Listen to My Song!"))}
_gl.anime = {i: {"type": "TV" if i in (0, 1, 2, 5, 6) else "Movie"} for i in range(9)}
_gl.members = {10: {0}, 11: {1}, 12: {2}, 13: {5}, 14: {6}}
check("film with the series in its title", [_gl.titled_show(x, g) for x, g in ((3, (10, 11, 12)), (4, (10, 11, 12)), (7, (13, 14)), (8, (10, 12)))], [11, 10, 13, None])
_gl.series[20] = {"id": 20, "name": "Pilot", "aid": 20, "eps": 1, "files": 1}; _gl.anime[20] = {"type": "TVSpecial"}
_gl.series[21] = {"id": 21, "name": "Film", "aid": 21, "eps": 1, "files": 0}; _gl.anime[21] = {"type": "Movie"}
_gl.series[22] = {"id": 22, "name": "Series", "aid": 22, "eps": 12, "files": 12}; _gl.anime[22] = {"type": "TV"}
check("a lone pilot stays with its show", [_gl.extra(x) for x in (20, 21, 22)], [True, False, False])
check("nothing for entries without files", [_gl.empty(x) for x in ([21], [21, 22], [22], [0])], [True, False, False, False])
from matcher import posters as _po
_ig = _po.is_guess
check("a TMDB page Shoko guessed", [_ig(["FirstAvailable"] * 50 + ["None"] * 28), _ig(["DateMatches"], ["Soukou Kihei Votoms: Case;Irvine"], ["Naruto OVA 7: Naruto, the Genie, and the Three Wishes, Believe It!"]),
    _ig(["DateMatches"] * 2, ["Creamy Mami: Long Goodbye"], ["Magical Angel Creamy Mami: Long Goodbye"]), _ig(["DateAndTitleMatches"] * 48 + ["None"] * 18), _ig([]), _ig(["DateMatches"], ["Seisenshi Dunbine"], [])], [True, True, False, False, False, False])
check("grouping logic reaches the AI", ["Hades" in _gr.rules_text(_r) and "Macross" in _gr.rules_text(_r) for _r in ({"universe": True, "spinoff": True},)], [True])
import tempfile as _tf
with _tf.TemporaryDirectory() as _d:
    os.makedirs(_d + "/Show")
    for _f in ("a.mkv", "b.mkv", "c.ass"): open(f"{_d}/Show/{_f}", "w").close()
    check("lost files", [[os.path.basename(p) for p in adopt.lost_files({"Show/a.mkv"}, (_d,), time.time() + x)] for x in (0, 9000)], [[], ["b.mkv"]])
check("longest show name first", [[x["title"] for x in g] for g in adopt._show_groups("[h] Mobile Suit Gundam ZZ S00E01 [BD].mkv", "Mobile Suit Gundam ZZ", {13674}, SHOWS)], [["Mobile Suit Gundam ZZ"], ["Mobile Suit Zeta Gundam"]])
check("show name with an accent", [x["title"] for g in adopt._show_groups("[AT] Pokemon Chronicles - 020 - Trouble In Big Town.mkv", "Pocket Monsters", set(), [{"title": "Pokémon"}, {"title": "Pokémon Chronicles"}]) for x in g], ["Pokémon Chronicles"])
adopt.http_pool.arr_req = lambda *a, **k: [{"quality": {"id": 30, "name": "Remux-1080p"}}]
WEB = {"quality": {"id": 3, "name": "WEBDL-1080p"}, "revision": {"version": 1}}
check("BDRemux is a remux", adopt._true_quality("radarr", "[M] Megazone 23 (1985) BDRemux.mkv", WEB)["quality"]["id"], 30)
check("a web release stays one", adopt._true_quality("radarr", "Film (2020) WEB-DL.mkv", WEB), WEB)
MZ = [{"title": "Megazone 23", "year": 1985, "runtime": 81, "tmdbId": 1}, {"title": "Megazone 23 III - Part 2 - Day of Liberation", "year": 1989, "runtime": 50, "tmdbId": 3},
      {"title": "Megazone 23 III - Part 1 - The Awakening of Eve", "year": 1989, "runtime": 52, "tmdbId": 4}]
adopt.http_pool.arr_req = lambda *a, **k: MZ
check("OVA film", adopt._film_by_name("Megazone 23 PART I", ("Episode", 1, "OVA", "1985-03-09"), 80.8), 1)
check("OVA film, part by title", adopt._film_by_name("Megazone 23 PART III", ("Episode", 2, "Day of Liberation", "1989-12-22"), 50.7), 3)
check("OVA film, not certain", adopt._film_by_name("Megazone 23 PART III", ("Episode", 2, "OVA", "1989-12-22"), 51), None)

# ---- films under a name Radarr reads
FC = hunter._film_clean_title
check("clean film name", FC("[Doki] Shakugan no Shana - The Movie [1920x1080 Hi10P BD FLAC]", "Shakugan no Shana: The Movie", 2007), "Shakugan no Shana: The Movie (2007) 1080p BluRay Hi10P FLAC-Doki")
check("clean film name, remux", FC("[M] Film BDRemux 1080p", "Film", 1985), "Film (1985) 1080p BluRay Remux")
check("clean film name, web", FC("Film.2020.720p.WEB-DL.AAC", "Film", 2020), "Film (2020) 720p WEB-DL AAC")
hunter.audit._title_df = lambda: {}
hunter.audit._word_weight = lambda w, df: 0.1 if w in ("the", "movie", "secret", "water", "blue") else 1.0
NAD = {"title": "Nadia: The Secret of Blue Water - The Motion Picture", "runtime": 86}
NN = [NAD["title"], "Nadia: The Secret of Blue Water"]
for rel, m, own, size, want in (
        ("[KAIXE] Nadia: The Secret of Blue Water - Nautilus Story [1080p HEVC Opus]", NAD, NN, 14e9, False),
        ("Nadia - The Secret of Blue Water - Movie 720p HDTV", NAD, NN, 2.3e9, True),
        ("Silent Mobius / Silent Moebius [Tipota][h264 10b]", {"title": "Silent Mobius 2", "runtime": 58}, ["Silent Mobius 2", "Silent Moebius"], 9e9, False),
        ("Silent Mobius Movie 2 [1080p]", {"title": "Silent Mobius 2", "runtime": 58}, ["Silent Mobius 2"], 3e9, True),
        ("Macross Delta The Movie-Absolute Live! OCR'd subs", {"title": "Macross Delta Absolute Live", "runtime": 110}, ["Macross Delta The Movie Absolute Live"], 1e5, False),
        ("[R] Shakugan no Shana Movie Extras (BD 720p)", {"title": "Shakugan no Shana", "runtime": 96}, ["Shakugan no Shana"], 9e8, False),
        ("Revival of Evangelion Death (True)^2 + End Of Evangelion DVD", {"title": "Evangelion Death True", "runtime": 73}, ["Revival of Evangelion Death True"], 4e9, False)):
    check("certain film: " + rel[:45], hunter._certain_film(rel, m, own, size), want)
check("clean film name, AVC", FC("Film.[BDRip.1080p.AVC.FLAC]", "Film", 2019), "Film (2019) 1080p BluRay x264 FLAC")
check("certain film: an episode", hunter._certain_film("Legend.Of.The.Galactic.Heroes.Seiran.Three.2019.E041080p.WEB.x264.1-U", {"title": "Legend Galactic Heroes Seiran 1", "runtime": 95}, ["Legend of the Galactic Heroes Seiran 1"], 3e9), False)
hunter.http_pool.arr_req = lambda *a, **k: [{"title": "Film A [720p]", "protocol": "usenet", "rejections": ["Unknown Movie"]}, {"title": "Film B", "protocol": "usenet", "rejections": ["Unknown is not wanted in profile", "Custom Formats  have score 0 below Movie's profile minimum 100"]},
                                                    {"title": "Film C", "protocol": "usenet", "rejections": ["Release is blocklisted"]}]
check("certain film: numbered", hunter._certain_film("Future Boy Conan - 11 (BDRip 1440x1080p x265 HEVC FLAC)[sxales]-xpost", {"title": "Future Boy Conan", "runtime": 123}, ["Future Boy Conan"], 3e9), False)
check("film override, year put in", hunter._film_override({"id": 1, "year": 2007}, ["Film 2007 B"], dry=True), "Film B")
check("film override order", hunter._film_override({"id": 1}, ["Film C", "Film B", "Film A [720p]"], dry=True), "Film B")
check("instalment between dots", hunter._small_numbers("Tenchi.the.Movie.2.The.Daughter.of.Darkness.1997.BluRay.1080p.TrueHD.5.1.AVC.HYBRID"), {2})
MDZ = ({"title": "Mo Dao Zu Shi Q (The Founder of Diabolism Q)"}, ["The Founder of Diabolism", "Mo Dao Zu Shi"])
check("the show, not its Q special", [hunter._only_the_show(r, *MDZ) for r in ("[Erai-raws] Mo Dao Zu Shi 2 - 01 ~ 08 [1080p]", "[X] Mo Dao Zu Shi Q [1080p]")], [True, False])
check("a special with a title of its own", hunter._only_the_show("[X] Show - Beach Trip", {"title": "Show: Beach Trip"}, ["Show"]), False)
RO = [{"id": i, "seasonNumber": 0, "title": t, "hasFile": False} for i, t in ((1, "Thus Spoke Kishibe Rohan #5: Millionaire Village"), (2, "Thus Spoke Kishibe Rohan #2: Mutsukabe Hill"), (6, "Thus Spoke Kishibe Rohan #9: The Run"))]
hunter.http_pool.arr_req = lambda *a, **k: RO
FI = [{"path": f"/d/[h] Thus Spoke Kishibe Rohan - {t} (1080p).mkv"} for t in ("05 - Millionaire Village", "02 - Mutsukabe Hill", "16 - At a Confessional", "09 - The Run")]
check("specials file by file", [i for _, i in hunter._specials_file_by_file(FI, 1, RO[2])], [1, 2, 6])
check("not among them", hunter._specials_file_by_file(FI[:2], 1, RO[2]), [])
GR = {"title": "Grisaia: Phantom Trigger - 03. Stargazer"}
hunter.config.ttl_cached = lambda k, ttl, f: [{"id": 9, "title": "Grisaia: Phantom Trigger"}] if k == "sonarr_series_list" else [{"title": "Stargazer", "hasFile": True}]
check("episode of its own series", hunter._special_in_other_series(GR, 1, "The Fruit of Grisaia"), "Grisaia: Phantom Trigger")
check("another title", hunter._special_in_other_series({"title": "Grisaia: Phantom Trigger - 04. Sunrise"}, 1, "The Fruit of Grisaia"), None)
RU = {"title": "Thus Spoke Kishibe Rohan #9: The Run"}
hunter.config.ttl_cached = lambda k, ttl, f: [{"id": 9, "title": "Thus Spoke Kishibe Rohan"}] if k == "sonarr_series_list" else [{"title": "Episode 9: The Run", "hasFile": True}]
check("'Episode 9: The Run'", hunter._special_in_other_series(RU, 1, "JoJo's Bizarre Adventure (2012)"), "Thus Spoke Kishibe Rohan")
body = {}
hunter._arr_indexer = lambda a, b: ("P", 1)
hunter.http_pool.arr_req = lambda *a, payload=None, **k: body.update(payload or {}) or {}
hunter._push("radarr", {"title": "F", "magnetUrl": "http://prowlarr:9696/6/download?x"}, {})
check("http link is no magnet", (body.get("downloadUrl"), body.get("magnetUrl")), ("http://prowlarr:9696/6/download?x", None))
body.clear()
hunter._push("radarr", {"title": "F", "magnetUrl": "magnet:?xt=1"}, {})
check("a real magnet stays", body.get("magnetUrl"), "magnet:?xt=1")
AV = [{"seasonNumber": 1, "runtime": r, "hasFile": True} for r in (17, 20, 28)]
hunter.config.ttl_cached = lambda k, ttl, f: [{"id": 9, "title": "Aria: The Avvenire"}, {"id": 8, "title": "Future Boy Conan"}] if k == "sonarr_series_list" else AV if k.endswith(":9") else AV * 9
check("film that is an OVA series", hunter._film_is_a_series({"title": "Aria the Avvenire", "runtime": 63}), "Aria: The Avvenire")
check("film named like its TV show", hunter._film_is_a_series({"title": "Future Boy Conan", "runtime": 123}), None)
check("numbered PV that is the special", [hunter._numbered_pv_special("/d/[Doremi].Love.Live!.PV05.Wonderful.Rush.[1280x720].mkv", {"title": t}) for t in ("Wonderful Rush", "Snow Halation")], [True, False])
rep = {"fallback_left": 0, "sent": [], "missed": [], "searched": [], "errors": []}
hunter._radarr_wanted = lambda: []
hunter.hunt_radarr(5, 0, rep)
check("films keep next-best searches", rep["fallback_left"], hunter.FILM_FALLBACKS)
hunter._own_search_ok = lambda *a: True
_mto = hunter._movie_title_ok
hunter._movie_title_ok = lambda t, m, o: 0.0 if "Heroes" in t else 1.0
MR = {"id": 106, "title": "My Hero Academia: All Might Rising", "runtime": 3}
check("Radarr's result for another film", [hunter._radarr_result_fits(x, MR, []) for x in (
    {"title": "All Might Rising", "mappedMovieId": 75, "size": 1e8}, {"title": "My.Hero.Academia.Heroes.Rising.2019", "mappedMovieId": 106, "size": 1e8},
    {"title": "All Might Rising", "mappedMovieId": 106, "size": 17e9}, {"title": "All Might Rising", "mappedMovieId": 106, "size": 4e8})], [False, False, False, True])
RA = {"id": 517, "title": "Ranma 1/2 the Movie: Big Trouble in Nekonron, China", "year": 1991}
hunter._ensure_table()
hunter._log("radarr:movie:517", "Ranma", int(__import__("time").time()), "Ranma Big Trouble (1991) 1080p  (released as: x)", "sent to Radarr")
hunter.http_pool.arr_req = lambda *a, **k: [{"eventType": "grabbed", "downloadId": "D1", "sourceTitle": "Ranma Big Trouble (1991) 1080p"}]
check("the Hunter's own download", [hunter._hunter_sent_for(RA, {"downloadId": d, "title": t}) for d, t in (("D1", "Ranma Movie 1 (1991)"), ("D2", "Ranma Movie 1 (1991)"), ("D1", "Ranma Movie 2 (1994)"))], [True, False, False])
import datetime as _dt
calls = []
engine.http_pool.shoko_req = lambda m, p, **k: calls.append(p)
_ep = lambda s, days: {"episodes": [{"season": s, "episode": 11, "air_date": (_dt.date.today() - _dt.timedelta(days=days)).isoformat()}]}
check("new weekly episode refreshes AniDB", (engine._refresh_stale_anidb(_ep(1, 0), [{"series_id": 1, "anidb_id": 18777}]), engine._refresh_stale_anidb(_ep(1, 0), [{"series_id": 1, "anidb_id": 18777}]),
                                             engine._refresh_stale_anidb(_ep(1, 400), [{"series_id": 1, "anidb_id": 5}])), (True, False, False))
db.init_db() if hasattr(db, "init_db") else None
with db.db_conn() as c:
    for i, ids, ep, age in ((901, "[]", None, "-30 hours"), (902, "[]", None, "-2 hours"), (903, "[5]", 5, "-30 hours")):
        c.execute("INSERT INTO proposals (file_id, rel_path, filename, status, episode_ids_json, episode_id, updated_at) VALUES (?,?,?,'pending',?,?,datetime('now',?))", (i, "a", "a", ids, ep, age))
check("unmatched files are tried again daily", engine._unmatched_to_retry(), {901})
KS = [{"id": 1, "title": "Rurouni Kenshin"}, {"id": 2, "title": "Rurouni Kenshin"}]
KE = {1: [{"id": 5, "seasonNumber": 0, "episodeNumber": 5, "title": "Trust & Betrayal: Act 4 - The Cross-Shaped Wound", "hasFile": False}, {"id": 4, "seasonNumber": 0, "episodeNumber": 4, "title": "Trust & Betrayal: Act 3 - The Previous Night at the Mountain Home", "hasFile": False}], 2: []}
kn = lambda t: (lambda g: g and (g[0]["id"], g[1]["id"]))(hunter._episode_slot_of(t, KS, lambda x: KE[x["id"]]))
check("a 'film' that is one OVA episode", [kn("Rurouni.Kenshin.Trust.and.Betrayal.S01E04.The.Cross-Shaped.Wound.1080p.DTS-HD.MA.5.1.AVC.REMUX-FraMeSToR.mkv"), kn("Rurouni.Kenshin.S01E04.Another.Title.1080p.mkv"), kn("Rurouni Kenshin 1080p.mkv")], [(1, 5), None, None])
check("file minutes", [round(hunter._file_minutes({"mediaInfo": {"runTime": t}})) for t in ("29:02", "1:57:00", "")], [29, 117, 0])
check("quality from the size", [((hunter._quality_by_size(x) or {}).get("quality") or {}).get("name") for x in ("[D].PV05.[1280x720].mkv", "x 1080p", "x")], ["HDTV-720p", "HDTV-1080p", None])
# ---- v10.143: code review
from matcher import adopt
_sp = [{"id": i, "seasonNumber": 0, "episodeNumber": i, "title": t, "airDate": f"2015-0{i}-01", "runtime": 24} for i, t in ((1, "Beach Trip"), (2, "School Festival"))]
_sl = lambda d: [e["id"] for e in adopt._slot_by_evidence("[G] Show - S00E02 [BD].mkv", [("Special", 9, "Snow Night Special", d)], 24.2, "Show", _sp) or []]
check("a special's length needs a date that agrees", [_sl("2019-01-01"), _sl("2015-02-20"), _sl("")], [[], [2], [2]])
_fr = lambda mid: [{"title": "Film X 1080p", "protocol": "usenet", "mappedMovieId": mid, "rejections": ["Unknown movie"]}]
_ov = []
for _mid in (75, 0, 106):
    hunter._SEARCHED.clear()
    hunter.http_pool.arr_req = lambda *a, _r=_fr(_mid), **k: _r
    _ov.append(hunter._film_override({"id": 106, "year": 2019}, ["Film X 1080p"], dry=True))
check("no override of another film's release", _ov, [None, "Film X 1080p", "Film X 1080p"])
_root = tempfile.mkdtemp()
for _d, _age in (("New show", 0), ("Old pack", 3 * 86400)):
    os.mkdir(os.path.join(_root, _d)); os.utime(os.path.join(_root, _d), (time.time() - _age,) * 2)
_um = adopt.unmanaged_folders
adopt.unmanaged_folders = lambda r: [os.path.join(_root, d) for d in os.listdir(_root)] if r == "/anime" else []
check("a new empty folder stays", (adopt.remove_emptied(), os.listdir(_root)), (1, ["New show"]))
adopt.unmanaged_folders = _um
def _boom(*a, **k): raise RuntimeError("timeout")
_h, _ids = {"episodes": [{"season": 0, "episode": 1, "air_date": "2020-01-01"}]}, [{"series_id": 1, "anidb_id": 7777}]
engine.http_pool.shoko_req = _boom; engine._refresh_stale_anidb(_h, _ids)
engine.http_pool.shoko_req = lambda *a, **k: {}
_r1 = engine._refresh_stale_anidb(_h, _ids)
with db.db_conn() as c: c.execute("UPDATE anidb_refreshed SET at=at-3700 WHERE anidb_id=7777")
check("a failed AniDB refresh is tried again after an hour", (_r1, engine._refresh_stale_anidb(_h, _ids), engine._refresh_stale_anidb(_h, _ids)), (False, True, False))
_fs, hunter._failed_since = hunter._failed_since, lambda k, s: True
for _t in ("Rel A", "Rel B"):
    hunter._log("sonarr:ep:4242", "x", int(time.time()), _t, "sent"); _got = hunter._sent_and_failed("sonarr:ep:4242")
hunter._failed_since = _fs
check("every failed release is remembered", (_got, hunter._sent_and_failed("sonarr:ep:4243")), ({"Rel A", "Rel B"}, set()))
# short films: writes recorded, nothing real touched
db.set_setting("guard_auto", "true"); config.ANIME_RADARR_URL = config.ANIME_RADARR_URL or "http://r"
_w, _own = [], audit.users_own_file
audit.users_own_file = lambda *a: False
def _short(name):
    _w.clear()
    hunter._log("radarr:movie:9001", "F", int(time.time()), "F", "sent")
    def req(app, method, path, **k):
        if method != "GET":
            _w.append(method + " " + path); return {}
        if path == "/api/v3/movie":
            return [{"id": 9001, "title": "Some Film", "runtime": 100, "movieFile": {"id": 5, "path": "/x", "mediaInfo": {"runTime": "50:00"}}}]
        if "history/movie" in path:
            return [{"id": 1, "eventType": "grabbed", "downloadId": "D"}, {"id": 2, "eventType": "downloadFolderImported", "downloadId": "D", "data": {"droppedPath": "/d/" + name}}]
        return []
    hunter.http_pool.arr_req = req
    v = hunter.resolve_short_films()
    return v[0][1].split(":")[0], [x for x in _w if "moviefile" in x or "failed" in x]
check("a short film goes only when its name says so", [_short("Some Film (1999) 1080p BluRay.mkv"), _short("Some.Film.S01E04.1080p.mkv")],
      [("kept", []), ("deleted", ["DELETE /api/v3/moviefile/5", "POST /api/v3/history/failed/1"])])
audit.users_own_file = _own
# ---- v10.144: Air was deleted as a duplicate of Samurai X
_df = {"air": 3, "samurai": 9}
check("The Motion Picture is no name", [hunter._same_title(a, b, _df) for a, b in (("Air: The Motion Picture", "Samurai X: The Motion Picture"), ("Space Pirate Queen: The Motion Picture", "Space Pirate Queen"),
      ("Pokémon: The First Movie - Mewtwo Strikes Back", "Pokémon the Movie: Mewtwo Strikes Back"))], [False, True, hunter._same_title("Pokémon: The First Movie - Mewtwo Strikes Back", "Pokémon the Movie: Mewtwo Strikes Back", _df)])
db.set_setting("guard_auto", "true"); config.ANIME_SONARR_URL = config.ANIME_SONARR_URL or "http://s"
_sr, hunter._special_in_radarr = hunter._special_in_radarr, lambda e, s="": "Film"
_own, audit.users_own_file = audit.users_own_file, lambda *a: False
def _dup(a, b):
    _w = []
    _q = {"quality": {"resolution": 1080}}
    def req(app, method, path, **k):
        if method != "GET": _w.append(method); return {}
        if path == "/api/v3/movie": return [{"id": 1, "title": "Film", "hasFile": True}]
        if path == "/api/v3/series": return [{"id": 2, "title": "Show", "seasons": [{"seasonNumber": 0, "statistics": {"episodeFileCount": 1}}]}]
        if "/episodefile/" in path: return {"id": 7, "quality": _q, "mediaInfo": {"runTime": a}}
        if "/moviefile" in path: return [{"id": 8, "quality": _q, "mediaInfo": {"runTime": b}}]
        return [{"id": 3, "episodeNumber": 1, "title": "Film", "hasFile": True, "episodeFileId": 7}] if "/episode?" in path else []
    hunter.http_pool.arr_req = req
    hunter.resolve_film_duplicates()
    return "DELETE" in _w
check("film duplicates need the same length", [_dup("1:31:00", "1:31:20"), _dup("1:31:00", "1:50:00"), _dup("", "1:31:00")], [True, False, False])
hunter._special_in_radarr = _sr; audit.users_own_file = _own
_se = dupres._slot_episodes
_ab = []
for _e in ({"id": 4, "seasonNumber": 0, "absoluteEpisodeNumber": 8}, {"id": 4, "seasonNumber": 0}, {"id": 4, "seasonNumber": 1, "absoluteEpisodeNumber": 8}):
    dupres._slot_episodes = lambda h, _e=_e: [_e]
    _ab.append(dupres._absolute_special({}))
dupres._slot_episodes = _se
check("specials with an absolute number are left to the Hunter", _ab, [[4], [], []])
_bq = lambda rel: {"id": 1, "title": rel, "movieFile": {"id": 5, "relativePath": rel, "quality": {"quality": {"name": "BR-DISK", "resolution": 1080}}}}
hunter.http_pool.arr_req = lambda a, m, p, **k: [_bq("K.mkv"), _bq("K.iso")] if p == "/api/v3/movie" else [{"quality": {"id": 7, "name": "Bluray-1080p"}}]
check("an mkv is no raw disc", hunter.fix_disc_quality(dry=True), ["K.mkv"])
check("the show's own Motion Picture", [hunter._franchise_same(a, b, c) for a, b, c in (("Nadia: The Motion Picture", "Nadia: The Secret of Blue Water", "Nadia: The Secret of Blue Water - The Motion Picture"),
      ("Air: The Motion Picture", "Air", "Samurai X: The Motion Picture"), ("Air: The Motion Picture", "Air", "Air Gear: The Motion Picture"))], [True, False, False])
hunter.http_pool.arr_req = lambda *a, **k: [{"quality": {"id": 3, "name": "WEBDL-1080p", "source": "webdl"}}, {"quality": {"id": 30, "name": "Remux-1080p", "source": "bluray"}}]
check("Sonarr's quality for Radarr", [hunter._radarr_quality({"quality": {"name": n, "source": "web"}})["quality"]["id"] for n in ("WEBDL-1080p", "Bluray-1080p Remux", "?")], [3, 30, 2])
_rc = {"id": 358, "title": "Robot Carnival", "year": 1991, "inCinemas": "1991-01-25T00:00:00Z", "digitalRelease": "1998-03-03T00:00:00Z", "physicalRelease": "1987-07-21T00:00:00Z"}
check("a film's earlier release year", (audit.movie_years(_rc), audit.movie_years({"year": 2019, "digitalRelease": "2020-01-01"}), audit.movie_years({"year": 1989, "secondaryYear": 1987})), ({1987, 1991}, {2019}, {1987, 1989}))
_hx = [("Hunter x Hunter (2011)", 2011), ("Hunter x Hunter", 1999), ("Berserk", 1997), ("Berserk (2016)", 2016)]
check("same name, other year", [audit._year_of_other_show(r, t, y, sy, _hx) for r, t, y, sy in (
    ("meow meow - Hunter x Hunter (2011) - S01E27 - 027 - Arrival [Bluray]", "Hunter x Hunter", 2011, 1999), ("Hunter x Hunter (1999) - S01E03", "Hunter x Hunter", 1999, 1999),
    ("Berserk.2016.S01E01.The.Dragonslayer.1080p", "Berserk (2016)", 2016, 2016), ("Berserk.2016.S01E01.The.Dragonslayer.1080p", "Berserk", 2016, 1997),
    ("Hunter x Hunter - S01E03 (DVD 2011)", "Hunter x Hunter", 2011, 1999), ("Ranma (2005) - 01", "Ranma", 2005, 1989))], [2011, None, None, 2016, None, None])
_sl = [("Berserk", 1), ("Berserk (2016)", 2), ("Black Jack", 3), ("Black Jack (2004)", 4), ("Nana", 5)]
_se = lambda *t: [{"seasonNumber": 1, "episodeNumber": n, "absoluteEpisodeNumber": n, "title": x} for n, x in t]
_so = {1: _se((2, "Band of the Hawk"), (9, "Assassination"), (3, "First Battle")), 2: _se((2, "The Holy Iron Chain Knights"), (9, "Blood Flow of the Dead"), (3, "Night of Miracles")),
       3: _se((1, "Clinical Chart 1: Iceberg, Chimaera Man")), 4: _se((1, "The Order of Operations")), 5: []}
check("the other show's episode title", [bool(audit._title_of_same_named(r, t, {"season": 1, "title": e}, _sl, _so.get)) for r, t, e in (
    ("Berserk.S01E02.The.Band.of.the.Hawk.1080p.BluRay.REMUX-KiNGSMAN", "Berserk (2016)", "The Holy Iron Chain Knights"), ("[BNDR] Berserk - 09 - Assassination [Dual Audio] [1080p]", "Berserk (2016)", "Blood Flow of the Dead"),
    ("Black.Jack.S01E01.The.Order.of.Operations.The.Vanished.Needle.1080p.ROKU", "Black Jack", "Clinical Chart 1: Iceberg, Chimaera Man"), ("Berserk.S01E02.The.Band.of.the.Hawk.1080p", "Berserk", "Band of the Hawk"),
    ("Berserk.2016.S01E03.Night.of.Miracles.1080p", "Berserk (2016)", "Night of Miracles"), ("[HorribleSubs] Berserk - 09 [1080p]", "Berserk (2016)", "Blood Flow of the Dead"), ("Nana - 01 - Prologue", "Nana", "Prologue"))],
      [True, True, True, False, False, False, False])
check("the grab guard knows it too", [audit.evaluate_grab_rules("radarr", f"Robot.Carnival.{y}.1080p.BluRay.Remux.AVC-X", "Robot Carnival", target_year=1991, target_ids={}, movie_meta=_rc)[0] == "blatant" for y in (1987, 1991, 1975)], [False, False, True])
audit.http_pool.arr_req = lambda *a, **k: _rc
check("also from the webhook, without dates", [audit.evaluate_grab_rules("radarr", f"Robot.Carnival.{y}.1080p.BluRay.Remux.AVC-X", "Robot Carnival", target_year=1991, target_ids={}, movie_meta={"id": 358, "title": "Robot Carnival", "year": 1991})[0] == "blatant" for y in (1987, 1975)], [False, True])
from matcher import llm_agent
_pn = llm_agent._proved_by_name
check("two own titles", [_pn("sonarr", t, ["Save Me! Lollipop", "Mamotte! Lollipop"], {2006}) for t in ("Save Me Lollipop -Mamotte! Lollipop_DVD_Dual Audio_Eng Subs_2003", "Save Me Lollipop -Other Show_DVD_2003", "Mamotte! Lollipop DVD")], [True, False, True])
check("the AI guard isn't asked about a proven name", [_pn("radarr", "Robot.Carnival.1987.USA.Repack.1080p.Blu-ray.Remux.AVC.LPCM.2.0-BluDragon", ["Robot Carnival"], {1987, 1991}),
      _pn("radarr", "Robot Carnival (1975) [BD]", ["Robot Carnival"], {1987, 1991}), _pn("radarr", "Robot Carnival 2 (1987)", ["Robot Carnival"], {1987}),
      _pn("sonarr", "Nana Maru San Batsu - Season 01 (S01) (BD Remux 1080p FLAC) [Moxie]", ["7O3X Fastest Finger First", "Nana Maru San Batsu"], set()),
      _pn("sonarr", "[G] Hello World and Another World - 01 [1080p]", ["Another World"], set())], [True, False, False, True, False])
check("numbers that count something", [hunter._own_numbers(t) for t in ("RE.cycle.of.the.PENGUINDRUM.2022.1080p.Blu-ray.Remux.AVC.TrueHD.5.1-LuckAni", "[G] Eden Movie 2 (2010) [1920x1080 x264 10bit FLAC 2.0] [1A2B3C4D]", "Film.2.1080p.DDP5.1.H.264")], [[], ["2"], ["2"]])
_pt = lambda n, t, y=2022: _mto(t, {"id": 1, "title": n, "year": y}, [n]) > 0
check("Part 1 has to be named", [_pt("RE:cycle of the PENGUINDRUM Part 1: Your Train Is the Survival Tactic", "RE.cycle.of.the.PENGUINDRUM.Your.Train.Is.the.Survival.Tactic.2022.1080p.TrueHD.5.1-X"),
      _pt("RE:cycle of the PENGUINDRUM Part 1: Your Train Is the Survival Tactic", "RE.cycle.of.the.PENGUINDRUM.Part.1.Your.Train.Is.the.Survival.Tactic.2022.1080p-X")], [False, True])
_nm = hunter._Names(["Mob Psycho 100 Reigen - The Miracle Psychic that Nobody Knows [KiyoshiStar] [Dual Audio] [720p]"])
check("a broken release by any punctuation", ["Mob.Psycho.100.Reigen-The.Miracle.Psychic.that.Nobody.Knows.[KiyoshiStar].[Dual.Audio].[720p]" in _nm, "Mob Psycho 100 Reigen [Other] [720p]" in _nm, "" in _nm], [True, False, False])
def _asp(app, method, path, **k):
    return {"seriesId": 5} if "episodefile" in path else [{"id": 9, "seasonNumber": 0, "absoluteEpisodeNumber": 2, "episodeFileId": 7, "monitored": True}, {"id": 8, "seasonNumber": 1, "absoluteEpisodeNumber": 4, "episodeFileId": 6, "monitored": True}]
audit.http_pool.arr_req = _asp
check("slots only the Hunter searches", [audit._absolute_special_slot(7), audit._absolute_special_slot(6)], [[9], []])
hunter.http_pool.arr_req = lambda *a, **k: [{"path": "/d/a.mkv", "quality": {"quality": {"id": 4}}}, {"path": "/d/b.mkv"}]
check("quality off the video", [hunter._quality_of_file("X", "/d/a.mkv"), hunter._quality_of_file("X", "/d/b.mkv")], [{"quality": {"id": 4}}, None])
check("Chapter 1 as '- 01'", [_mto(f"[Erai-raws] Princess Principal - Crown Handler - {x} [1080p][7D25ADF1].mkv", {"id": 1, "title": "Princess Principal Crown Handler: Chapter 1", "year": 2021}, ["Princess Principal Crown Handler: Chapter 1"]) > 0 for x in ("01", "02")], [True, False])
# ---- v10.151: whose poster is it
from matcher import posterpick as _pk
_T = lambda n: (("tmdb:9", n))
_e1 = {"sid": 1, "tv": True, "seasons": {_T(1), ("tvdb", 1)}}; _e2 = {"sid": 2, "tv": True, "seasons": {_T(2), ("tvdb", 2)}}; _e3 = {"sid": 3, "tv": True, "seasons": {_T(2), ("tvdb", 3)}}; _ov = {"sid": 4, "tv": False, "seasons": {_T(0)}}
_es = [_e1, _e2, _e3, _ov]; _own = _pk.owners(_es)
check("seasons that are one entry's alone", _own, {_T(1): 1, ("tvdb", 1): 1, ("tvdb", 2): 2, ("tvdb", 3): 3})
_sp, _pk.same_picture = _pk.same_picture, lambda a, b: a == b
_cv = {1: ["c1"], 2: ["c2"], 3: ["c3"], 4: []}
_pf = lambda c, sg, e: _pk.proof(dict({"season": "x"}, **c), sg, e, _es, _own, _cv)
check("proof of a season's poster", [bool(_pf({"listed": _T(1)}, "z", _e1)), _pf({"listed": _T(1)}, "z", _e2), _pf({"listed": _T(2)}, "z", _e2), bool(_pf({"listed": ("tvdb", 2)}, "z", _e2)), _pf({"listed": _T(1)}, "c2", _e1), bool(_pf({"listed": _T(2)}, "c3", _e3)), _pf({}, "z", _e1), _pf({}, "z", _ov), bool(_pf({"film": 4}, "z", _ov)), _pf({"film": 4}, "z", _e1)],
      [True, None, "", True, None, True, "", None, True, None])
from matcher import tmdb_page as _tp, imgsig
_pg = lambda n, y, g=(16,), k="title": {k: n, "release_date": f"{y}-01-01", "genre_ids": list(g)}
check("its own TMDB page", [_tp.fits(t, y, n, k, p) > 0 for t, y, n, k, p in (
    (["\u88c5\u7532\u9a0e\u5175\u30dc\u30c8\u30e0\u30ba Case;IRVINE", "Soukou Kihei Votoms: Case;Irvine"], 2010, 1, "movie", _pg("\u88c5\u7532\u9a0e\u5175\u30dc\u30c8\u30e0\u30ba Case; IRVINE", 2010)),
    (["Dragon Ball Super"], 2015, 131, "tv", _pg("Dragon Ball Super", 2015)), (["Dragon Ball Super"], 2015, 131, "movie", _pg("Dragon Ball Super", 2016)),
    (["Black Clover"], 2016, 1, "tv", _pg("Black Clover", 2017)), (["Pikachu 2000"], 1999, 2, "movie", _pg("Pikachu 2001", 2000)), (["Recently"], 2014, 1, "movie", _pg("Recently", 2014, ())),
    (["Macross 7"], 1994, 49, "tv", _pg("Macross Plus", 1994)), (["Kyousougiga (2013)"], 2013, 10, "tv", _pg("Kyousougiga", 2013)))], [True, True, False, False, False, False, False, True])
_pp = {"season": "x", "w": 1000, "page": ("movie", 7)}
check("proof by its own page", [bool(_pk.proof(dict(_pp, **x), "z", dict(_e1, pages=p, guess=True), [dict(_e1, pages=p), _ov], {}, {1: [], 4: []})) for x, p in (({}, [("movie", 7)]), ({}, []), ({"w": 700}, [("movie", 7)]), ({"more_seasons": True}, [("movie", 7)]))], [True, False, False, False])
_fl = lambda f: imgsig.flaw({"cols": 24, "rows": 36, "map": [f(c, r) for r in range(36) for c in range(24)]})
check("padded pictures and bare logos", [bool(x) for x in (_fl(lambda c, r: 255 if r < 9 or r > 26 else 60 + 7 * (c * 5 + r) % 90), _fl(lambda c, r: 255 if r not in (16, 17, 18) else 90), _fl(lambda c, r: 30 + (c * 37 + r * 53) % 190), _fl(lambda c, r: 255 if (c - 12) ** 2 + (r - 22) ** 2 > 130 else 40 + (c * 37 + r * 53) % 150))], [True, True, False, False])
check("no poster worth keeping", [_pk.poor_cover({"w": w, "h": h}) for w, h in ((400, 225), (354, 354), (400, 565), (220, 340), (355, 600))], [True, True, False, True, False])
_kb = {"alt": True, "key": "k", "w": 845, "text": False}
check("the first suggestion stays", [_pk.keep_first(dict(_kb, **b), {"certain": c, "best": dict({"w": 2000, "text": False}, **n)}) for b, c, n in (({}, True, {"w": 660, "text": True}), ({}, True, {}), ({"text": None, "w": 460}, True, {"text": True}), ({"text": None}, False, {}), ({"why": "x"}, False, {}))], [True, False, False, True, False])
check("a relative's show", _pk.proof({"season": "fanart.tv", "tvdb": 80675}, "z", dict(_e1, tvdb=121611), [dict(_e1, tvdb=121611), _ov], {}, {1: [], 4: []}), None)
check("a guessed page proves nothing", [_pk.proof(c, "z", dict(_e1, guess=True, shows=[9]), [_e1, _ov], {}, {1: [], 4: []}) for c in ({"season": "x", "show": 9}, {"season": "x", "film": 1}, {"season": "x", "listed": _T(1)})], [None, None, None])
check("the only TV entry owns the show's posters", bool(_pk.proof({"season": "x"}, "z", _e1, [_e1, _ov], {}, {1: [], 4: []})), True)
_pk.same_picture = _sp
_im = lambda w, h, lang=None, v=0: {"w": w, "h": h, "lang": lang, "votes": v}
check("large and clean first", [sorted([_im(2000, 3000, "ja", 9), _im(1000, 1500, None, 9), _im(2000, 3000, None, 1)], key=_pk.order, reverse=True)[i]["w"] for i in (0, 1)] + [_pk.big_enough(_im(*x)) for x in ((900, 1350), (2000, 3000, "de"), (2000, 1125), (1000, 1426))], [2000, 1000, False, False, False, True])
# ---- v10.153: extra copies in one download, files already on disk
_v = lambda n, eid=None, mb=80: {"path": f"/d/{n}.mkv", "size": mb * 1e6, "episodes": [{"id": eid}] if eid else []}
_dx = lambda *v: [x["path"][3:-4] for x in hunter._drop_extra_copies(list(v))]
check("best of several sizes, 00 left out", [_dx(_v("[H] Tylor - 06 [720p]", 6, 51), _v("[H] Tylor - 06 [1080p]", 6, 85)), _dx(_v("[RUE]_Crystania_-_01_-_Chaos_Ring_[A]", 1), _v("[RUE]_Crystania_-_00v2_[B]")), len(_dx(_v("Show - 05 [1080p]", 5), _v("Other Show - 05 [1080p]", 5))), len(_dx(_v("Show - 01", 1), _v("Show - 07"))), len(_dx(_v("Show - 00"))), len(_dx(_v("Show - 01", 1), _v("Show - 100 [x]")))],
      [["[H] Tylor - 06 [1080p]"], ["[RUE]_Crystania_-_01_-_Chaos_Ring_[A]"], 2, 2, 1, 2])
check("a checksum is not an ending", [bool(hunter._RE_EXTRA_FILE.search(x)) for x in ("[RUE]_Crystania_-_03_-_Chaos_Ring_[7203ED67]", "Show ED2", "Show_ED2", "Show - NCED01")], [False, True, True, True])
from matcher import missing as _ms
_n = int(time.time()) if "time" in globals() else int(__import__("time").time())
_mr = lambda res, **k: dict({"result": res, "last_hunt": _n, "misses": 1, "pushed_at": None}, **k)
check("why it is missing", [_ms.cause(None, True, 90), _ms.cause(None, False, 90), _ms.cause(None, False, 3), _ms.cause(_mr("sent to Sonarr", pushed_at=_n - 9), False, 90), _ms.cause(_mr("3 release(s) found, but Sonarr maps none of them"), False, 90), _ms.cause(_mr("Sonarr rejected: x"), False, 90), _ms.cause(_mr("nothing found on your indexers", pushed_at=5), False, None)], ["downloading", "never", "new", "sent", "unnamed", "refused", "nothing"])
check("the page escapes titles", ("<b>x" in _ms.page({"never": [("Film", "<b>x", "1999", "", "", 0)]}), "&lt;b&gt;x" in _ms.page({"never": [("Film", "<b>x", "1999", "", "", 0)]}), _ms.why("Sonarr rejected: Custom Formats AV1 have score -10000 below")), (False, True, "AV1 only"))
_rel = [{"title": "Reigen.[KiyoshiStar].[1080p]", "guid": "a", "indexerId": 1, "customFormatScore": 50, "rejections": ["Custom Formats x have score 50 below Series profile minimum 100"]}, {"title": "Reigen [Other]", "guid": "b", "indexerId": 1, "customFormatScore": 5, "rejections": ["Custom Formats x have score 5 below Series profile minimum 100"]}]
hunter.http_pool.arr_req = lambda a, m, p, **k: _rel if m == "GET" else {}
check("a broken release is not the next best", [(hunter._next_best("sonarr", "episodeId=1", lambda r: True, f) or [None])[0] for f in ((), hunter._Names(["Reigen [KiyoshiStar] [1080p]"]))], ["Reigen.[KiyoshiStar].[1080p]", "Reigen [Other]"])
_nm = hunter._Names([]); _nm.families = {hunter._family(x) for x in ("WingmanR.S01E33-2B1C", "Kinnikuman - 005")}
check("a set without subtitles stays out", [x in _nm for x in ("WingmanR.S01E38-2B1C", "Kinnikuman - 092", "[Saiko] Kinnikuman - 092 [1080p]", "Wingman S01E38 Johnny-englishsubs", "")], [True, True, False, False, False])
import inspect as _in
check("every last-resort search gets the failed names", (_in.getsource(hunter.hunt_sonarr).count(", failed)"), _in.getsource(hunter.hunt_radarr).count(", failed)")), (3, 1))
from matcher import subcheck as _sc
check("a line of dialogue, not a sign", [_sc.english_line(x) for x in ("I already told you...", "But, I was too busy, and you did all the work.", "MILITARY SURPLUS", "LONDON DRY GIN", "a o ~ i e s", "Viste bem aquilo? Parecia um demonio.", "")], [True, True, False, False, False, False, False])
_tr, _fr, _rd, _ld = _sc.tracks, _sc.frames, _sc.read, _sc.os.listdir
_sc.os.listdir = lambda d: ["b.en.srt"]
_sc.frames = lambda p, m: [p] * (30 if "few" not in p else 5)
_sc.read = lambda j: "what are you doing here?" if "hard" in j else "XX ~"
def _vd(path, has=False, au=("jpn",), mins=24):
    _sc.tracks = lambda p: (has, list(au), mins)
    return _sc.check(path)[0]
check("does the file have subtitles", [_vd("/x/a.mkv", has=True), _vd("/x/b.mkv"), _vd("/x/a.mkv", au=("jpn", "eng")), _vd("/x/hard.mkv"), _vd("/x/a.mkv"), _vd("/x/few.mkv"), _vd("/x/a.mkv", mins=4)], ["yes", "yes", "yes", "yes", "no", "unsure", "unsure"])
_sc.tracks, _sc.frames, _sc.read, _sc.os.listdir = _tr, _fr, _rd, _ld
import tempfile as _tf2, os as _o2
from matcher import rawswap as _rs
_dd2 = _tf2.mkdtemp(); config.DB_PATH, _odb = _dd2 + "/t.db", config.DB_PATH
_rs._table()
with _rs.db.db_conn() as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS delete_log (ts INTEGER, arr TEXT, file_id INTEGER, path TEXT, caller TEXT, reason TEXT)")
_calls, _epf = [], {}
def _rarr(a, m, p, **k):
    if m != "GET":
        _calls.append((m, p.split("?")[0], (k.get("payload") or {}).get("name")))
        if m == "DELETE": _o2.remove(f"{_dd2}/new{p.rsplit('/', 1)[1]}.mkv")
        return {}
    if "/episode/" in p: return {"id": 1, "episodeFileId": _epf[int(p.rsplit("/", 1)[1])]}
    if "/episodefile/" in p: return {"path": f"{_dd2}/new{p.rsplit('/', 1)[1]}.mkv"}
    return {"records": []}
_rs.http_pool.arr_req = _rarr
_ot, _oc = _rs.subcheck.tracks, _rs.subcheck.check
_rs.subcheck.tracks = lambda p: (False, ["jpn"], 24)
_rs.subcheck.check = lambda p: {"new101.mkv": ("yes", "subtitle track"), "new102.mkv": ("no", "none"), "new103.mkv": ("unsure", "?")}[_o2.path.basename(p)]
_ff = []
for _i in (1, 2, 3, 4):
    open(f"{_dd2}/old{_i}.mkv", "w").write(f"old{_i}"); _epf[10 + _i] = _i; _ff.append((_i, f"{_dd2}/old{_i}.mkv", 10 + _i))
_st = _rs.start(5, "S", _ff, {"title": "R", "guid": "g", "indexerId": 1})
for _i in (1, 2, 3):   # Sonarr swaps three of them
    _o2.remove(f"{_dd2}/old{_i}.mkv"); open(f"{_dd2}/new{100 + _i}.mkv", "w").close(); _epf[10 + _i] = 100 + _i
_rs.step()
with _rs.db.db_conn() as _c:
    _sts = [r[0] for r in _c.execute("SELECT state FROM raw_swap ORDER BY file_id")]
check("swap: old copy dropped only for a subtitled one", [_st, _sts, sorted(_o2.listdir(_dd2))[:9] and sorted(x for x in _o2.listdir(_dd2) if not x.startswith("t.db"))],
      [4, ["done", "restored", "unsure", "wait"], ["new101.mkv", "new103.mkv", "old2.mkv", "old3.mkv.rawhold", "old4.mkv", "old4.mkv.rawhold"]])
_pi = lambda n, eids, mb=300: {"path": n + ".mkv", "size": mb * 1e6, "episodes": [{"id": x} for x in eids]}
check("swap: only the waiting episodes go in", [x["path"] for x in _rs.plan_import([_pi("a", [1]), _pi("a2", [1], 500), _pi("b", [2]), _pi("c", [3, 4]), _pi("d", [])], {1, 3})], ["a2.mkv"])
with _rs.db.db_conn() as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS hunt_failed (item_key TEXT, title TEXT, at INTEGER, PRIMARY KEY (item_key, title))")
    _c.executemany("INSERT OR IGNORE INTO hunt_failed VALUES (?,?,1)", [(f"sonarr:ep:{n}", "Kai.S02-RMZ") for n in range(3)] + [("sonarr:ep:9", "Other-X")])
    _c.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)")
    _c.executemany("INSERT OR IGNORE INTO hunt_failed VALUES (?,?,1)", [(f"sonarr:ep:{n}", f"Eye.21.S01E{n}.DUAL-OLY") for n in range(20, 23)])
hunter.learn_raw(["Eye.21.S01E20.DUAL-OLY"])
check("a set sent one episode at a time", [_rs.subcheck._raw_set(x) for x in ("Eye.21.S01E99.DUAL-OLY", "Eye.21.S01E99.DUAL-OTH")], [True, False])
_srt = lambda ls: "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{x}\n\n" for i, x in enumerate(ls, 1))
check("one word and a letter", [audit._title_score(r, [n], {}) >= 0.5 for r, n in (("Level 1 Demon Lord and One Room Hero", "Level E"), ("Level E", "Level E"), ("Level E Complete", "Level E"), ("Wallflower", "The Wallflower"))], [False, True, True, True])
_ost, hunter._season_titles = hunter._season_titles, lambda s: {"hunter x hunter greed island": 3, "greed island": 3}
check("the next season's title is longer", [hunter._own_title_season(t, {}) for t in ("Hunter x Hunter: Greed Island  Season 1 [Yellow-Flash]", "Hunter x Hunter: Greed Island Final  Season 1 [Yellow-Flash]", "[X] Greed Island 05 [DVD]")], [3, None, 3])
_yf = lambda n, v="v2": f"[Yellow-Flash]_Hunter_X_Hunter_-_Greed_Island_-_{n}_[{v}][DVD][1F55358A].mkv"
_ge = [{"id": 700 + n, "seasonNumber": 3, "episodeNumber": n, "hasFile": n == 2, "monitored": True} for n in range(1, 9)]
_gf = lambda names: {n: e["id"] for n, e in hunter.own_title_files(names, {}, _ge).items()}
check("a pack read by its files", [_gf([_yf("01"), _yf("02"), _yf("03"), _yf("OP"), _yf("ED")]), _gf([_yf("01"), "[X] Something Else - 02.mkv"]), _gf([_yf("01"), _yf("01", "v3")]), _gf([_yf("01"), _yf("09")]), _gf([])],
      [{_yf("01"): 701, _yf("03"): 703}, {}, {}, {}, {}])
_lk = lambda t: {"osomatsu san ouma de kobanashi": [{"title": "Osomatsu-san: Ouma de Kobanashi", "type": "SPECIAL"}], "osomatsu san": [{"title": "Osomatsu-san", "type": "TV"}]}.get(t, [])
check("a special sent as episode 1", [hunter._is_a_special(l, {"osomatsu san"} if own else set(), _lk) for l, own in ((["[HorribleSubs] Osomatsu-san - Ouma de Kobanashi - 01 [1080p].mkv"], 1),
      (["[HorribleSubs] Osomatsu-san - 01 [1080p].mkv"], 1), (["[HorribleSubs] Osomatsu-san - 01 [1080p].mkv"], 0), (["[X] Unknown - 01.mkv"], 1), ([], 1))], ["Osomatsu-san: Ouma de Kobanashi", None, None, None, None])
from matcher import http_pool as _hpx
_oh = _hpx.arr_req
_hpx.arr_req = lambda *a, **k: {"records": [{"episodeId": 86361, "sourceTitle": "Ajin - S00E03 - BD 1080p) [AEOG]", "episode": {"seasonNumber": 0}}]}
check("sent for one special", [hunter._sent_for("X", [{"item_key": f"sonarr:ep:{i}", "pushed_title": t}]) for i, t in ((86361, "Ajin - S00E03 - BD 1080p) [AEOG]  (released as: Ajin Part 2 OVA)"), (86361, "Something else"), (5, "Ajin - S00E03 - BD 1080p) [AEOG]"))],
      [{"sonarr:ep:86361"}, set(), set()])
_hpx.arr_req = _oh
_so = hunter._short_ova({"hunter x hunter original video animation": 2, "greed island": 3})
_sst, hunter._season_titles = hunter._season_titles, lambda s: _so
check("OVA for Original Video Animation", [(hunter._own_title_season(t, {}), hunter._own_title_number(t)) for t in ("Hunter x Hunter OVA - 08 [AKU] [525C22FC]", "[AonE&N!] Hunter X Hunter OVA 2 - 08 [A7978B49]", "Hunter x Hunter - 08 [X]", "Hunter X Hunter - OVA 2")], [(2, (8, 8)), (None, (2, 8)), (None, (8, 8)), (None, (2, 2))])
hunter._season_titles = lambda s: dict(_so, **{"x greed island final": 4, "hunter x hunter greed island final": 4})
check("searched by the season's title", hunter._own_title_searches({"title": "Hunter x Hunter"}, {2, 4, 1}), ["hunter x hunter ova", "hunter x hunter greed island final"])
hunter._season_titles = _sst
check("a title ending in Final", hunter._clear_titles({"greed island": 3, "greed island final": 4, "attack on titan final": 4}), {"greed island": 3, "greed island final": 4})
check("a game is no special", [hunter._not_a_video(t) for t in ("codex-danganronpa.another.episode.ultra.despair.girls", "Danganronpa.V3-CODEX", "[Moxie] Date A Live S00E02 (BD Remux 1080p)", "Runeterra - 01 [1080p]", "Code Geass - Rune-chan - 02")], [True, True, False, False, False])
_ado = {"title": "Much Ado About Nothing", "airDate": "2014-09-24", "seasonNumber": 0, "episodeNumber": 1}
check("a stage play is no OVA", [hunter._names_other_work(t, _ado, "Brynhildr in the Darkness", {"much", "ado", "nothing"}) for t in ("BBC.Much.Ado.About.Nothing.2022.1080p.HDTV.x265.AAC.MVGroup.Forum", "Much.Ado.About.Nothing.1993.1080p.BluRay", "Much Ado About Nothing (2014) 1080p", "Much Ado About Nothing 1080p")], [True, True, False, False])
_ll = lambda b: [{"title": "Sousei no Aquarion: Myth of Emotions", "year": 2025, "synonyms": ["Aquarion Myth of Emotions"]}, {"title": "Aquarion Evol", "year": 2012}]
_ltc, config.ttl_cached = config.ttl_cached, lambda k, t, f: f()
check("a later anime of the name", [hunter._carries_later_anime(t, {"title": "Aquarion (2005)"}, y, _ll) for t, y in (("SubsPlease-Sousei no Aquarion-Myth of Emotions-11-720p-A5F0D4E1", 2005), ("meow meow - AQUARION Myth of Emotions (2025) - S01E09", 2005),
      ("[X] Sousei no Aquarion - 11 [BD]", 2005), ("Aquarion Evol - 03", 2012))], [True, True, False, False])
config.ttl_cached = _ltc
check("a name Sonarr reads back", [hunter._readable_name({"id": 1, "title": "Hunter x Hunter", "year": 1999}, {"id": 5, "seasonNumber": 2, "episodeNumber": 1}, lambda t, i, e: ok in t) for ok in ("(1999)", "Hunter - S02", "never")], ["Hunter x Hunter (1999)", "Hunter x Hunter", "Hunter x Hunter"])
from matcher import audit as _au
_pe = [{"seasonNumber": 1, "episodeNumber": 10, "title": "Fear"}, {"seasonNumber": 1, "episodeNumber": 2, "title": "Bond"}, {"seasonNumber": 1, "episodeNumber": 13, "title": "Episode 13"}]
check("a regular episode by number and title", [_au.names_regular_episode(n, t, _pe) for n, t in (("Pandora Ghost Urn S01E10 Fear.mkv", "Ghost Urn"), ("S01E02-Life as a Teacher [59E9BB21].mkv", "Life as a Teacher"), ("X.Reawakened.S01E10.1080p.mkv", "Y"),
      ("Solo.Leveling.S01E00.How.to.Get.Stronger.mkv", "How to Get Stronger"), ("X.S01E13.1080p.mkv", "Z"), ("X.S00E10.Fear.mkv", "Z"))], [(1, 10), None, None, None, None, None])
check("no special", [bool(_au._no_episode_reason(*a)) for a in ((0, None, 25, "codex-danganronpa.another.episode", "Danganronpa"), (164, "eng", 25, "BBC.Much.Ado.About.Nothing.2022", "Brynhildr in the Darkness"), (100, "eng", 25, "Afro.Samurai.The.Movie", "Afro Samurai"),
      (0, None, 25, "FutureDiary_CS_D5.ISO", "The Future Diary"), (120, "jpn", 25, "Some Movie", "Show"), (100, "eng", 0, "Movie", "Show"), (24, "jpn", 25, "x", "Show", (1, 10)))], [True, True, False, False, False, False, True])
check("a cut is no title of its own", _au._is_another_you_have("Afro.Samurai.Resurrection.2009.Director's.Cut.m1080p", None, "Afro Samurai", "The Movie (Director's Cut)", [("Afro Samurai: Resurrection", 100)]), "Afro Samurai: Resurrection")
_sst, hunter._season_titles = hunter._season_titles, lambda s: {"youjo shachou r": 2}
_pt = {"title": "Cute Executive Officer", "alt_titles": ["Youjo Shachou"]}
_pr = lambda t, mb=2700, **k: dict({"title": t, "downloadUrl": "x", "protocol": "usenet", "size": mb * 10**6}, **k)
_pae = [{"seasonNumber": s_, "episodeNumber": n} for s_ in (1, 2) for n in range(1, 14)]
_dp = lambda sn, *ts: [r["title"] for r in hunter._direct_packs([_pr(t) for t in ts], {"id": 0, "title": "Cute Executive Officer", "year": 2021}, sn, 13, _pae, _pt, set(), set(), 100)]
check("packs by the Japanese name", [_dp(1, "[A] Youjo Shachou S01 [1080p]", "[A] Youjo Shachou - 05 [1080p]", "[A] Youjo Shachou 01-13 [1080p]", "[A] Youjo Shachou 01-06 [1080p]", "[A] Youjo Shachou R S01 [1080p]", "[Moozzi2] Youjo Shachou S01", "[A] Youjo Senki S01 [1080p]"),
      _dp(2, "[A] Youjo Shachou S01 [1080p]", "[A] Youjo Shachou R S01 [1080p]", "[A] Youjo Shachou R Season 1 [1080p]", "[A] Youjo Shachou [Batch]")],
      [["[A] Youjo Shachou S01 [1080p]", "[A] Youjo Shachou 01-13 [1080p]"], ["[A] Youjo Shachou R S01 [1080p]", "[A] Youjo Shachou R Season 1 [1080p]"]])
hunter._season_titles = _sst
check("a film with a year before BRRip", hunter._names_other_work("46.00 2013-11-12 Much Ado About Nothing 2012 BRRip XvidHD 720p-NPW", _ado, "Brynhildr in the Darkness", {"much", "ado", "nothing"}), True)
check("raws and Erai-raws", [bool(hunter._RE_RAWS.search(t)) for t in ("[Erai-raws] Youjo Shachou - 01", "[Lilith-Raws] X - 01", "[NanakoRaws].X.R.-.02", "[X] Luck of the Draw - 02", "X (raw) 03")], [False, True, True, False, True])
check("a film for a short special", [_au.film_for_short_special(*a) for a in (("[Techmod] Ajin Movies 1-3 (BD 1080P)", "The Shinya Nakamura Incident", 25), ("[Techmod] Ajin Movies 1-3 (BD 1080P)", "The Shinya Nakamura Incident", 25, 107), ("[X] Show Movie", "Side Story", 25, 26),
      ("[X] Show The Movie", "The Movie", 100), ("[X] Ajin OAD - 01", "The Shinya Nakamura Incident", 25), ("[X] Ajin Movie + Shinya Nakamura Incident", "The Shinya Nakamura Incident", 25), ("[X] Show Movie", "Side Story", 0))], [True, True, False, False, False, False, False])
check("long vowels", [hunter._short_vowels(t) for t in ("getter robo gou", "yuusha oh gaogaigar", "honoo no toukyuuji dodge danpei", "getter robo g", "the soul taker")], ["getter robo go", "yusha oh gaogaigar", "hono no tokyuji dodge danpei", "getter robo g", "the soul taker"])
check("Getter Robo Go is Gou", [hunter._short_ova({"getter robo gou": 3, "getter robo g": 2}).get(k) for k in ("getter robo go", "getter robo g")], [3, 2])
check("names compared without long vowels", [hunter._names_exactly(t, {"title": "Yuusha Raideen", "alt_titles": []}) for t in ("[X] Yusha Raideen - 05 [480p]", "[X] Yuusha Raideen - 05", "[X] Yusha Raideen Z - 05")], [True, True, False])
_ke = [{"seasonNumber": 2, "episodeNumber": 18, "absoluteEpisodeNumber": 43, "title": "Like I'd Lose!!"}, {"seasonNumber": 2, "episodeNumber": 17, "absoluteEpisodeNumber": 42, "title": "Can We Do That"}]
check("a regular episode by absolute number and title", [_au.names_regular_episode(n, "Can We Do That One More Time? (Episode 41.5)", _ke) for n in ("Kuroko's Basketball - Episode 43 - Like I'd Lose 1080p BDRip.mkv", "Kuroko's Basketball - 41.5 - Can We Do That One More Time.mkv", "Kuroko's Basketball - Like I'd Lose.mkv")], [(2, 18), None, None])
_es = [{"seasonNumber": 0, "title": "Final Episode: One More Time - Lord Don't Slow Me Down Part-A"}, {"seasonNumber": 0, "title": "Final Episode: One More Time"}]
check("a special in its own slot", [_au.names_its_slot(r, {"season": 0, "title": t}, _es) for r, t in (("Eureka Seven Ao - Final Episode One More Time v2.mkv", "Final Episode: One More Time"), ("X - Final Episode - One More Time - Lord Don't Slow Me Down Part-A.mkv", "Final Episode: One More Time"), ("X - 01.mkv", "Final Episode: One More Time"))], [True, False, False])
_awe = [{"id": 900 + n, "seasonNumber": 1, "episodeNumber": n, "absoluteEpisodeNumber": n, "airDate": "2019-10-01"} for n in (1, 2, 3)]
_aws = {"id": 0, "title": "Another World (2019)", "year": 2019}
check("no episode in an audio tag or a batch", [sorted(hunter._direct_picks([_pr(t, 700)], _aws, {e["id"]: e for e in _awe}, _awe, {"title": "Another World (2019)", "alt_titles": ["Hello World"]}, set(), set())) for t in ("Hello.World.2019.1080p.BDRip.AC-3.x265.", "[X] Another World - 03 [1080p][AC-3]", "[X] Another World - Batch 1 (Episode 01 ~ 03)")], [[], [903], []])
from matcher import speclinks as _sl
check("a short is no film", [_sl.fits_length(1, rt, lambda anidb_id: {"episode_minutes": m}) for rt, m in ((2, 90), (25, 90), (2, 3), (0, 90), (2, None))], [False, True, True, True, True])
check("a film or another episode in a special's slot", [bool(_au._no_episode_reason(*a)) for a in ((87, "jpn", 2, "Kuroko's Basketball Winter Cup Highlights - 01", "Kuroko's Basketball", None, "NG-Shuu 3 2"), (24, "jpn", 24, "Kuroko's Basketball - Episode 43 - Like I'd Lose", "Kuroko's Basketball", None, "Can We Do That One More Time (Episode 41.5)"),
      (24, "jpn", 24, "Kuroko's Basketball - Episode 41.5", "Kuroko's Basketball", None, "Can We Do That One More Time (Episode 41.5)"), (24, "jpn", 24, "[X] Kuroko - S00E19", "Kuroko's Basketball", None, "Can We Do That One More Time (Episode 41.5)"), (5, "jpn", 3, "X", "X", None, "Short"))], [True, True, False, False, False])
check("a stage musical is live action", [hunter._live_action({"title": "X", "airDate": "", "overview": o}, {}) for o in ("Musical by the Takarazuka Revue. In modern day France", "A stage play of the manga.", "The girls play in a band and stage a concert.", "Players meet again.")], [True, True, False, False])
check("a recap says so", [hunter._no_recap(t, st) for t, st in (("[DmonHiro] Cardcaptor Sakura S01  - Clear Card Arc (BD, 720p)", "Clear Card Arc: Recap"), ("[X] Cardcaptor Sakura Clear Card - Recap", "Clear Card Arc: Recap"), ("[X] Show S00E08", "Recap"), ("[X] Show OVA", "The OVA"))], [True, False, False, False])
_sst, hunter._season_titles = hunter._season_titles, lambda s: {"getter robo go": 3, "getter robo gou": 3}
_gg = [{"id": 800 + n, "seasonNumber": 3, "episodeNumber": n, "hasFile": False, "monitored": True} for n in range(1, 51)]
check("finished files Sonarr can't read", [[e["id"] for v in hunter._by_own_title([{"path": "/d/" + p} for p in ps], {}, _gg) for e in v["episodes"]] for ps in (["[LonelyChaser] Getter Robo Go - 02 [EBD4A1C5].mkv"], ["[X] Something - 02.mkv"], ["[X-Raws] Getter Robo Go - 03.mkv"], ["Getter Robo Go - 04.mkv", "Other.mkv"])], [[802], [], [], []])
hunter._season_titles = _sst
_mx = ["[Moxie] xxxHOLiC - S00E01 (BD Remux).mkv", "[Moxie] xxxHOLiC - S00E02 (BD Remux).mkv"]
check("pack counting from 1", [hunter.renumbered_pack("[Moxie] xxxHOLiC S00E02-E03 (BD)", x) for x in (_mx, [_mx[1]], ["a S00E02.mkv", "a S00E03.mkv"], ["a S00E01.mkv", "a S00E03.mkv"], ["a.mkv", _mx[0]])], [{_mx[0]: 2, _mx[1]: 3}, {}, {}, {}, {}])
_ccs = [("%02d - Sakura And Thing %d.mkv" % (n, n), 7e8, 1) for n in range(1, 23)] + [("00 - Sakura And The Two Bears.mkv", 3e8, None), ("Clean Opening 1.mkv", 7.6e7, None)]
_cct = ["Clear Card Arc Prologue: Sakura and the Two Bears", "Clear Card Arc: Recap", "Leave It to Kero!"]
check("the special isn't in it", [hunter._without_the_special(a, {b}, c) for a, b, c in (
    (_ccs, "Clear Card Arc: Recap", _cct), (_ccs, _cct[0], _cct), ([("Clean Ending.mkv", 4.7e7, None), ("Pandoradio 1.mkv", 3.2e7, None)], "Ghost Urn", ["Ghost Urn", "Pandoradio #1"]),
    ([("[X] Show OVA - 01.mkv", 5e8, 1)], "The OVA", ["The OVA"]), ([("Strange.mkv", 5e8, None)], "The OVA", ["The OVA"]), ([], "The OVA", ["The OVA"]))],
      ["the regular season", None, "only extras", None, None, None])
check("may be another special", [audit._copy_of_special(*a) for a in (("Toradora.S00E06.OVA.Bluray.720p", "Toradora! Recap", 26.5, 3, 26.47, 25), ("Toradora! Recap", "Toradora! Recap", 26.5, 3, 26.47, 25),
    ("X.S00E06.OVA", "The Beach", 26.5, 25, 26.47, 25), ("X.S00E06.OVA", "The Beach", 26.5, 3, 24.0, 25), ("X.S00E06.OVA", "The Beach", 26.5, 3, 26.47, 5))], [True, False, False, False, False])
_pic = {n: bytes((i * k) % 251 for i in range(576)) for n, k in (("a", 7), ("b", 31))}
check("same picture", [audit.same_picture("a", x, 1500, lambda p, at: _pic[p] if p in _pic else bytes(576)) for x in ("a", "b")] + [audit.same_picture("z", "z", 1500, lambda p, at: bytes(576))], [True, False, False])
_le, _bi = clients.shoko_list_episodes, animedb.by_id
def _ep(i, t, d="", m=None, ty="Episode", n=1): return {"episode_id": i, "title": t, "air_date": d, "duration_min": m, "type": ty, "number": n, "has_file": False}
_wks = {1: [_ep(10, "Dawn Memories", "2025-05-01", 24, n=5)] + [_ep(30 + k, f"Other Title {k}", "", 24, n=k) for k in range(8)], 2: [_ep(11, "Dawn Memories", "2025-12-01", 86, n=3), _ep(12, "Across the Seven Seas", "", 86)],
        3: [_ep(13, "OVA", "1990-11-09", 55)], 4: [_ep(14, "OVA", "1988-12-21", 60)], 5: [_ep(15, "Compel", "2015-11-27", 105), _ep(16, "Confront", "2016-05-06", 106, n=2)],
        6: [_ep(17, "The Goodbye Kiss", "2010-12-20", 24, n=12)], 7: [_ep(18, "Sword Art Offline: Ordinal Scale", "2017-09-27", 15, "Special")]}
clients.shoko_list_episodes = lambda sid, **k: _wks[sid]
animedb.by_id = lambda **k: None
def _mbn(title, st, sids, names, mins, day="", movie=False, fn="x.mkv"):
    h = {"title": st, "media_type": "movie" if movie else "show", "year": int(day[:4] or 0) if day else 0, "episodes": [] if movie else [{"season": 0, "episode": 1, "title": title, "air_date": day}]}
    r = engine.match_by_name(h, [{"series_id": a, "name": b} for a, b in zip(sids, names)], fn, {"duration_min": mins})
    return r and r[1]["episode_id"]
check("specials by name", [_mbn("Omnibus 03: Dawn Memories", "Summer Pockets", (1, 2), ("Summer Pockets", "Summer Pockets Movie"), 86.2, "2025-12-01"),
    _mbn("Hell's Wind", "Violence Jack", (3, 4), ("Violence Jack: Hell's Wind", "Violence Jack: Evil Town"), 54.6, "1990-11-09"),
    _mbn("", "Ajin: Demi-Human – Confront", (5,), ("Ajin Collection",), 106, "2016-05-06", True, "Ajin Confront (2016).mkv"),
    _mbn("The Goodbye Kiss (Hadairo Shougeki Version)", "Samurai Girls", (6,), ("Samurai Girls",), 24, "2010-12-20"),
    _mbn("Sword Art Offline: Ordinal Scale", "Sword Art Online", (7,), ("Sword Art Online the Movie: Ordinal Scale",), 23.7, "2017-09-27"),
    _mbn("Dawn Memories", "Summer Pockets", (1, 2), ("Summer Pockets", "Summer Pockets Movie"), 0, ""),
    _mbn("TBA", "Summer Pockets", (1, 2), ("a", "b"), 86, "")], [11, 13, 16, None, None, None, None])
_wks[8] = [_ep(80 + k, f"Eizou Hakusho II: The {n} Chapters", "", m, "Special", 6 + k) for k, (n, m) in enumerate((("Hiei", 25), ("Kuwabara", 18.1), ("Kurama", 20), ("Yusuke", 25)))]
check("a rounded length", [_mbn(f"Eizou Hakusho: {n}", "Yu Yu Hakusho", (8,), ("Yu Yu Hakusho: Ghost Files",), m, "1996-02-07") for n, m in (("Kurama", 17.4), ("Yusuke", 21.6), ("Hiei", 19.1), ("Yusuke", 12), ("Kuwabara", 14))], [82, 83, 80, None, None])
clients.shoko_list_episodes, animedb.by_id = _le, _bi
check("a film's stories need lengths", [engine._segments_of_film([{"duration_min": 85}, {"duration_min": m}], {"duration_min": 85}) for m in (None, 1)], [False, True])
check("the release says the episode's title", [audit._carries_title(*a) for a in (("[Anime Time] Pokemon - 1213 - The Road Most Traveled.mkv", "The Road Most Traveled!", "Pokémon: To Be a Pokémon Master"),
    ("[Anime Time] Pokemon - 01 - Pokemon I Choose You.mkv", "The Road Most Traveled!", "Pokémon"), ("Yu Yu Hakusho - 12.mkv", "Yu Yu Hakusho", "Yu Yu Hakusho"), ("Gantz (2004) - S00E02 - Gantz", "Gantz", "Gantz"))], [True, False, False, False])
_s0 = [{"episodeNumber": 1, "title": "Since That Day (Recap)"}, {"episodeNumber": 7, "title": "Ilse's Notebook: Memoirs of a Scout Regiment Member"}]
check("another special's title", [audit._names_other_special(r, {"episode": n, "title": t}, 1, _s0, "Attack on Titan") for r, n, t in (("[LostYears] Attack on Titan S00E01 - Ilse's Notebook (WEB)", 1, "Since That Day (Recap)"),
    ("Attack on Titan S00E07 Ilse's Notebook", 7, "Ilse's Notebook: Memoirs of a Scout Regiment Member"), ("Attack on Titan S00E01", 1, "Since That Day (Recap)"))], [_s0[1]["title"], None, None])
def _rf(i, res, t, sn=3): return {"id": i, "seasonNumber": sn, "mediaInfo": {"resolution": res, "runTime": t}}
_old = [_rf(i, "960x720", "23:28") for i in range(9)]
check("a remake among old episodes", [[f["id"] for f in audit.remake_suspects(x, y)] for x, y in ((_old + [_rf(50, "1920x1080", "23:00")], 1986), (_old + [_rf(50, "1920x1080", "23:28")], 1986),
    (_old + [_rf(50, "1920x1080", "23:00")], 2010), (_old[:3] + [_rf(50, "1920x1080", "23:00")], 1986), (_old + [_rf(50, "720x480", "23:00")], 1986), (_old + [_rf(50 + k, "1920x1080", "24:03", 7) for k in range(20)], 1986), (_old[:4] + [_rf(20 + k, "960x720", "23:28", 1) for k in range(6)] + [_rf(50 + k, "1920x1080", "23:00") for k in range(9)], 1986))], [[50], [], [], [], [], [], list(range(50, 59))])
_bar = bytes(0 if c in (0, 1, 2, 3, 28, 29, 30, 31) else 40 + (r * c) % 180 for r in range(18) for c in range(32)); _full = bytes(40 + (r * c) % 180 for r in range(18) for c in range(32))
check("bars left and right", [audit._fills_the_width("x", 1400, lambda p, t: b) for b in (_bar, _full, bytes(576))], [False, True, None])
_rb = [("S03E04 - Dangerous Shun!", "Saint Seiya - S03E04 - DUAL 1080p WEB x264 -NanDesuKa (CR)", "a remake"), ("S03E05", "Shoko ED2K: x || Pre-import: a/SAINT.SEIYA.Knights.of.the.Zodiac.S03E05.A.Leap.of.Faith.1080p.CR.WEB-DL-VARYG.mkv", "remake")]
check("removed once, refused after", [bool(audit._removed_before(r, "Saint Seiya", [{"season": 3, "episode": n}], rows=[x for x in _rb if x[0].startswith(f"S03E{n:02d}")])) for r, n in (
    ("Saint Seiya - S03E04 - DUAL 1080p WEB x264 -NanDesuKa (CR).mkv (Japanese, English Dubs)", 4), ("[DragsterPS] Saint Seiya S03E04 [720p] [Multi-Audio]", 4), ("SAINT.SEIYA.Knights.of.the.Zodiac.S03E05.A.Leap.of.Faith.1080p.CR.WEB-DL-VARYG", 5),
    ("Saint Seiya - S03E05 - DUAL 1080p WEB x264 -NanDesuKa (CR)", 5), ("Saint Seiya - S03E04 - MULTi 1080p WEB x264 -NanDesuKa (CR).mkv", 4), ("Saint Seiya - S03E04 - DUAL 1080p WEB x264 -OtherGrp (CR).mkv", 4))], [True, False, True, False, True, False])
check("a season for a special", [hunter._season_for_special(t, {"runtime": m}, gb * 10**9) for t, m, gb in (("Pandora In The Crimson Shell Ghost Urn S01 1080p BluRay x264-URANiME", 25, 16), ("Big Order S01+OVA 1080p BDRip", 25, 12),
    ("[Medex] Planetarian Snow Globe S01 [BDRip 1080p x264 FLAC 24bit]", 37, 3), ("[Moxie] xxxHOLiC S00E02-E03 (BD Remux 1080p)", 25, 16), ("Cyborg 009 vs Devilman S01 BluRay 1080p REMUX", 30, 9))], [True, False, False, False, False])
check("only the show in common", [engine._only_share_the_show(a, b, {"title": t}) for a, b, t in (("InuYasha: Kuroi Tessaiga", "InuYasha and Detective Conan Secret Conversation", "InuYasha"),
    ("Birth of a Metal Devil", "Birth of the Metal Devil", "Detroit Metal City"), ("Overlord: Ple Ple Pleiades 2", "Ple Ple Pleiades 2", "Overlord"), ("OVA 1", "The Beach Episode Again", "X"), ("Reunion", "InuYasha Reunited", "InuYasha"))], [True, False, False, False, False])
_lt, _sb, _le = animedb.lookup_title, clients.shoko_by_anidb, clients.shoko_list_episodes
animedb.lookup_title = lambda t, **k: [{"title": t, "anidb_id": 7323, "type": "SPECIAL", "episodes": 1, "year": 2008, "episode_minutes": 29}]
clients.shoko_by_anidb = lambda a, cache=None: {"series_id": 5, "name": "InuYasha: Kuroi Tessaiga", "anidb_id": a}
clients.shoko_list_episodes = lambda *a, **k: [{"episode_id": 77, "type": "Episode", "number": 1, "title": "Complete Movie", "has_file": False}]
_oe = lambda t, d, m: (lambda r: r and r[1]["episode_id"])(engine._own_entry_by_title({"title": "InuYasha", "episodes": [{"season": 0, "episode": 5, "title": t, "air_date": d}]}, {"duration_min": m}))
check("an anime of its own", [_oe("InuYasha: Kuroi Tessaiga", "2008-07-30", 29.7), _oe("InuYasha: Kuroi Tessaiga", "2008-07-30", 95), _oe("InuYasha: Kuroi Tessaiga", "2001-07-30", 29.7), _oe("InuYasha", "2008-07-30", 29.7)], [77, None, None, None])
animedb.lookup_title, clients.shoko_by_anidb, clients.shoko_list_episodes = _lt, _sb, _le
check("a sample is no special", [bool(audit._no_episode_reason(m, "jpn", 25, r, "Pandora")) for m, r in ((1.0, "pandora.e11.1080p.bluray.x264-uranime-sample.mkv"), (1.0, "Pandora Short.mkv"), (24, "Pandora sample.mkv"))], [True, False, False])
check("fits the small model", [http_pool._fits({"messages": [{"role": "user", "content": "x" * n}], "options": {"num_ctx": 8192, "num_predict": 300}}) for n in (1000, 60000)], [True, False])
_sreg = [{"seasonNumber": 3, "episodeNumber": n, "title": f"Chapter {n} of War"} for n in range(1, 25)] + [{"seasonNumber": 1, "episodeNumber": 5, "title": "The Beach Trip"}]
check("titled despite its number", [hunter._titled_despite_number(t, {"title": st}, "Slime", _sreg) for t, st in (("Slime.S03E48.Digression.Luminus.Memories.1080p.CR.WEB-DL-VARYG", "Digression: Luminus Memories"),
    ("Slime.S03E10.Chapter.10.of.War.1080p", "Digression: Luminus Memories"), ("Slime.S01E05.The.Beach.Trip.1080p", "The Beach Trip"), ("Slime.S03E12.Digression.Luminus.Memories.1080p", "Digression: Luminus Memories"))], [True, False, False, True])
_ovl = [{"id": 40 + n, "episodeNumber": 41 + n, "title": f"Pure Pure Pleiades - Clementine Fugitive Version Episode {n}"} for n in (1, 2, 3)] + [{"id": 99, "episodeNumber": 1, "title": "Movie 1 The Undead King"}]
check("told apart by a number", [hunter._the_only_special(t, _ovl[k], _ovl, True, "Overlord") for t, k in (("Overlord (2015) - S00E44 - Pure Pure Pleiades Clementine Fugitive Version Episode 3 [WEBDL-1080p][AV1]", 2),
    ("Overlord (2015) - S00E44 - Pure Pure Pleiades Clementine Fugitive Version Episode 3 [WEBDL-1080p][AV1]", 1), ("Overlord Pure Pure Pleiades Clementine Fugitive Version [1080p]", 0), ("[x] Overlord Pure Pure Pleiades Clementine Fugitive Version Episode 2 [1080p]", 1))], [True, False, False, True])
_gs, _mi, _le = db.get_setting, clients.shoko_mediainfo, clients.shoko_list_episodes
db.get_setting = lambda k, d="": "true" if k == "ai_auto_sure" else _gs(k, d)
clients.shoko_mediainfo = lambda *a, **k: {"duration_min": 23.0}
clients.shoko_list_episodes = lambda *a, **k: [{"episode_id": 9, "duration_min": 24, "has_file": False}]
_sm = lambda f, why="fits", flag="", eid=9: engine._sure_ai_match(1, {"source": "AI Agent", "series_id": 3, "episode_ids": [eid], "reason": why, "meta_flag": flag, "_file": f})
check("sure AI matches", [_sm("Kurokos Basketball - S00E10 - Tip-off.mkv"), _sm("Saint Seiya (1986) - S03E05 - 104 - Death.mkv"), _sm("Show - S00E02 - X.mkv", "[Arr Check: removed before] sure"), _sm("Show - S00E02 - X.mkv", flag="early_release"),
    _sm("Show - S00E02 - X.mkv", eid=8), _sm("Ajin Confront (2016).mkv"), _sm("")], [True, False, False, False, False, True, False])
db.get_setting, clients.shoko_mediainfo, clients.shoko_list_episodes = _gs, _mi, _le
_sr = http_pool.shoko_req
def _xr(src): return lambda m, u, **k: {"List": [{"ID": 5}]} if "PathEndsWith" in u else {"SeriesIDs": [{"EpisodeIDs": [{"Source": src}]}] if src else []}
_hs = []
for _src in ("AniDB", "User", None):
    http_pool.shoko_req = _xr(_src); _hs.append(audit._hash_says({"path": "/a/b.mkv"}))
http_pool.shoko_req = _sr
check("AniDB knows the file", _hs, [True, False, False])
_ar = http_pool.arr_req
def _raise(msg):
    def f(*a, **k): raise RuntimeError(msg)
    return f
_at = []
for _f in (lambda *a, **k: {"id": 1}, _raise("HTTP 404 on x"), _raise("timed out")):
    http_pool.arr_req = _f; _at.append(audit.arr_file_there("sonarr", 1))
http_pool.arr_req = _ar
check("the file is still there", _at, [True, False, True])
check("the part isn't the episode", [bool(audit.release_season_conflict(r, [{"season": sn, "episode": n, "title": t}], [0, 1, 2, 3, 4, 5, 6])) for r, sn, n, t in (
    ("[Commie] Lupin the Third Part 6 - Volume 2 [BD 1080p AAC]", 1, 6, "Rainy Afternoons Are Dangerous!"), ("Lupin III - Part 6 - 18 - 1080p WEB", 1, 6, "Rainy Afternoons"), ("Lupin III - Part 6 - 18 - 1080p WEB", 6, 18, "X"),
    ("Show - 06 - The Plan Part 6 [1080p]", 1, 6, "The Plan Part 6"), ("Lupin III Part 1 - EP06", 1, 6, "Rainy"))], [True, True, False, False, False])
_reg = [{"type": "Episode", "number": n, "air_date": "2026-12-%02d" % n, "duration_min": 25} for n in range(1, 14)]
check("one-hour finale", [engine._double_finale(_reg, _reg[k], [{"air_date": d}], {"duration_min": m}) for k, d, m in ((12, "2026-12-13", 47.3), (11, "2026-12-12", 47.3), (12, "2026-11-01", 47.3), (12, "2026-12-13", 90))], [True, False, False, False])
_uy = [{"episodeNumber": 1, "title": "Urusei Yatsura All-Star All-Out Attack!"}, {"episodeNumber": 3, "title": "Urusei Yatsura 1: Only You"}]
check("the show's other name", [bool(audit._names_other_special("Urusei.Yatsura.S00E01.1982.1080p.BluRay.REMUX-ZR", {"episode": 1, "title": _uy[0]["title"]}, 1, _uy, sh)) for sh in ("Those Obnoxious Aliens Urusei Yatsura", )], [False])
with db.db_conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS arr_audits (audit_key TEXT PRIMARY KEY, arr_type TEXT, title TEXT, target_label TEXT, status TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    c.execute("DELETE FROM arr_audits WHERE title='RO Show'")
    c.executemany("INSERT INTO arr_audits (audit_key, arr_type, title, target_label, status, updated_at) VALUES (?, 'sonarr', 'RO Show', ?, ?, CURRENT_TIMESTAMP)",
                  [(f"ro:{n}", "S01E06 (x)", "blocklisted" if n < 3 else "open") for n in range(4)] + [("ro:9", "S01E07 (x)", "open")])
check("refused often", [audit._refused_often("ro:3"), audit._refused_often("ro:9"), audit._refused_often("nope")], [True, False, False])
_dd = ("S03E02 - The Twin Pillars", "[Erai-raws] Ginga Eiyuu Densetsu - Die Neue These - Gekitotsu - 02 [1080p]", "Wrong Duplicate Episode! Valid copy already exists")
check("a doubtful removal counts from the second", [bool(audit._removed_before("[Erai-raws] Ginga Eiyuu Densetsu - Die Neue These - Gekitotsu - 02 [1080p].mkv", "LOGH", [{"season": 3, "episode": 2}], rows=[_dd] * n)) for n in (1, 2)]
      + [bool(audit._removed_before("[EJF] Honey and Clover - 12.5 [DVD 576p FLAC AC3] (Dual Audio)", "H", [{"season": 0, "episode": 1}], rows=[("S00E01", "[EJF] Honey and Clover - 12 [DVD 576p FLAC AC3] (Dual Audio)", "a remake")]))], [False, True, False])
check("search words", [hunter._plain_query(x) for x in ("Gundam GQuuuuuuX -Beginning-", "Unless… ~Next Shine~", "Re:Zero K-ON! I'll", "Haikyu!!")], ["Gundam GQuuuuuuX Beginning", "Unless Next Shine", "Re:Zero K-ON I'll", "Haikyu"])
from matcher import animedb as _adb
_lt = _adb.lookup_title
_adb.lookup_title = lambda t, limit=8: [{"title": "Kidou Senshi Gundam: GQuuuuuuX", "type": "TV", "year": 2025}, {"title": "Kidou Senshi Gundam: GQuuuuuuX - Beginning", "type": "MOVIE", "year": 2025}] if "GQ" in t else [{"title": "Mirai Shounen Conan", "type": "TV", "year": 1978}, {"title": "Mirai Shounen Conan: Kyodaiki Gigant no Fukkatsu", "type": "MOVIE", "year": 1984}]
check("a film whose name is also the series' synonym", [hunter._is_the_tv_show("[LinRip] Mobile Suit Gundam GQuuuuuuX -Beginning- [BDRip 1080p]", {"year": 2025}), hunter._is_the_tv_show("Future Boy Conan [neo1024] [DVD h264]", {"year": 1979})], [False, True])
_adb.lookup_title = _lt
_ya = {"title": "Space Battleship Yamato", "year": 1977, "runtime": 145}
check("another show's episode is not the film", [hunter._certain_film(t, _ya, ["Space Battleship Yamato"], 5e9) for t in ("Space.Battleship.Yamato.2199-18-SUB.1080p.BluRay.x264.DHD", "Space Battleship Yamato 1977 1080p BluRay x264", "[Yameii] Uchuu Senkan Yamato - 02 | Space Battleship Yamato [1080p]")], [False, True, False])
_a8 = {"title": "Area 88 Act III: Burning Mirage", "year": 1986, "runtime": 95}
check("a film by its act", [_mto(t, _a8, [_a8["title"]]) >= 0.9 for t in ("Area 88 - Act 3 - [DVDrip 936x702 X264-10bit ac3]", "Area 88 - Act 2 - [DVDrip]", "[Metal] Area 88 1985 OVA (DVD)")], [True, False, False])
check("two acts are no film", hunter._film_release_ok("Area 88 - Act 1 & 2 - [DVDrip 936x702 X264]", _a8, [_a8["title"]]), False)
check("a pack or a numbered episode is no film", [hunter._certain_film(t, {"title": n, "year": y, "runtime": 100}, [n], 5e9) for t, n, y in (("(Femme) Uchuu Senkan Yamato (Space Battleship Yamato) 2199 [BD 10-bit 720p AAC]", "Space Battleship Yamato", 1977), ("[EG]Giant Robo The Animation The Day The Earth Stood Still 07(1080p 10bit)", "Giant Robo: The Day the Earth Stood Still", 1992), ("Giant Robo The Day the Earth Stood Still (1992) [1080p]", "Giant Robo: The Day the Earth Stood Still", 1992))], [False, False, True])
from matcher import subcheck as _sc
check("nothing to read", [_sc._nothing_to_read({"mediaInfo": m}) for m in ({"audioLanguages": "jpn", "subtitles": ""}, {"audioLanguages": "jpn/eng"}, {"audioLanguages": "jpn", "subtitles": "eng"}, {"audioLanguages": "und"}, None)], [True, False, False, True, False])
from matcher import dupres as _dr
_oa, _om, _on = _dr.http_pool.arr_req, _dr.arrs.monitor, []
with db.db_conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS delete_log (ts INTEGER, arr TEXT, file_id INTEGER, path TEXT, caller TEXT, reason TEXT)")
    c.execute("INSERT INTO delete_log (ts, arr, file_id, path, caller, reason) VALUES (1,'sonarr',1,'/anime/Berserk (2016) [tvdb-307111]/Berserk (2016) - S01E11 - 011 - Shadows of Ideas.mkv','shoko_release_pass < auto_guard','')")
_dr.http_pool.arr_req = lambda a, m, p, **k: [{"id": 5, "tvdbId": 307111, "title": "Berserk (2016)", "monitored": True}] if p.endswith("/series") else [
    {"id": 90, "seasonNumber": 1, "episodeNumber": 10, "hasFile": True, "monitored": True}, {"id": 91, "seasonNumber": 1, "episodeNumber": 11, "hasFile": False, "monitored": False}]
_dr.arrs.monitor = lambda ids, on: _on.append((ids, on))
db.set_setting("slots_given_back", "[]")
check("a slot given up is wanted again, once", (_dr.give_back_slots(), _dr.give_back_slots(), _on), (["Berserk (2016) S01E11"], [], [([91], True)]))
_dr.http_pool.arr_req, _dr.arrs.monitor = _oa, _om
check("says it is dubbed", [hunter.says_dubbed(t) for t in ("Pokemon Chronicles 1998 Complete DVD-RIP x264 English Dub", "Pocket Monsters Side Stories Season 1 [Eng Dub]", "Pokemon.Chronicles.S01.Dual.Audio.DVD", "Pokemon Chronicles Pal H264 AC-3", "Show S01 English AI Dub Dual Audio", "Show [English Subbed]", "Pokemon S08E09 Vanity affair 1080p JC WEB-DL x264 (AAC 2.0) [Hin+Tel+Tam+Eng]-T0Bi")], [True, True, True, False, False, False, True])
hunter._ensure_table()
with db.db_conn() as c:
    c.execute("INSERT OR REPLACE INTO hunt_log (item_key, label, last_hunt, misses) VALUES ('sonarr:fill:1:3','x',1,2)")
check("a bigger pack after two searches", [hunter._gap_cap("sonarr:fill:1:3"), hunter._gap_cap("sonarr:fill:1:4")], [60, 0])
_tc = config.ttl_cached
config.ttl_cached = lambda k, t, f: [{"name": "FR Anime Tier 03", "specifications": [{"name": "Galactic"}, {"name": "TTN"}]}] if k == "sonarr_customformats" else _tc(k, t, f)
check("penalised for the show's own name", [hunter._penalised_for_its_name({"title": t}, "FR Anime Tier 03") for t in (
    "[koala] Legend of the Galactic Heroes (1988) Season 3 (055-086) (BD 720p x264 Opus)", "[Galactic] Naruto - 05 [1080p]", "[TTN] Legend of the Galactic Heroes - 05", "Naruto.S01E05.VOSTFR.1080p-TTN")], [True, False, False, False])
config.ttl_cached = _tc
_pe = [{"id": 1, "seasonNumber": 8, "episodeNumber": 9, "title": "Vanity Affair"}, {"id": 2, "seasonNumber": 8, "episodeNumber": 10, "title": "Where's Armaldo?"}, {"id": 3, "seasonNumber": 8, "episodeNumber": 11, "title": "Episode 12"}]
_pq = lambda t, mb=500: {"title": t, "size": mb * 10**6, "protocol": "usenet", "downloadUrl": "x"}
def _bt(*ts):
    return {i: r["title"] for i, r in hunter._by_episode_title([_pq(t) for t in ts], {"title": "Pokémon", "runtime": 25}, {e["id"]: e for e in _pe}, _pe, {"title": "Pokémon", "alt_titles": []}, set(), set()).items()}
check("found by the episode's title", [_bt("Pokemon S08E09 Vanity affair 1080p JC WEB-DL x264 (AAC 2.0) [Hin+Tel+Tam+Eng]-T0Bi", "Pokemon - S08E09 - Vanity Affair"), _bt("Pokemon S09E08 Vanity Affair 1080p"), _bt("Some Show S08E09 Vanity Affair"), _bt("Pokemon - 0373-08x09 Advanced 101 Battle 09 - Vanity Affair [ColdFusion][70AD4284]"), _bt("Pokemon Episode 12")],
      [{1: "Pokemon S08E09 Vanity affair 1080p JC WEB-DL x264 (AAC 2.0) [Hin+Tel+Tam+Eng]-T0Bi"}, {}, {}, {1: "Pokemon - 0373-08x09 Advanced 101 Battle 09 - Vanity Affair [ColdFusion][70AD4284]"}, {}])
_oa, _qs = hunter._ask_prowlarr, []
hunter._ask_prowlarr = lambda q, m=False: _qs.append(q) or [{"title": "a"}, {"title": q}]
check("accents are searched both ways", (len(hunter._prowlarr_ask("Pokémon Vanity Affair")), len(hunter._prowlarr_ask("Naruto")), _qs), (3, 2, ["Pokemon Vanity Affair", "Pokémon Vanity Affair", "Naruto"]))
hunter._ask_prowlarr = _oa
_ad = ["Ace of Diamond", "Diamond no Ace"]
check("another programme inside", [bool(audit.another_program(i, _ad, {"audioLanguages": l, "runTime": r}, 24)) for i, l, r in (("Mother.Undercover.S01E03.720p.WEB.h264-EDITH", "eng", "52:22"), ("Mother.Undercover.S01E03.720p.WEB.h264-EDITH", "jpn", "52:22"),
    ("Mother.Undercover.S01E03", "eng", "23:40"), ("[Erai-raws] Diamond no Ace - 35 [1080p]", "eng", "52:22"), ("a8f3c2e19b", "eng", "52:22"), ("Mother.Undercover.S01E03", "und", "52:22"))], [True, False, False, False, False, False])
check("dots back to spaces", [audit.with_spaces(t) for t in ("[Erai-raws].Diamond.no.Ace-Act.II.Second.Season.Part.2-07.[1080p.CR.WEB-DL.AVC.AAC][MultiSub][C87C27A8]", "Diamond.No.Ace.S01E11.1080p.CR.WEB-DL.AAC2.0.H.264-playWEB", "[SubsPlease] Ace - 05 (1080p)")],
      ["[Erai-raws] Diamond no Ace-Act II Second Season Part 2 - 07 [1080p.CR.WEB-DL.AVC.AAC][MultiSub][C87C27A8]", "Diamond.No.Ace.S01E11.1080p.CR.WEB-DL.AAC2.0.H.264-playWEB", "[SubsPlease] Ace - 05 (1080p)"])
_calls, _prof = [], {"p": 4}
def _rad(arr, method, path, payload=None, **k):
    if method == "PUT":
        _prof["p"] = payload["qualityProfileId"]
        _calls.append(_prof["p"])
    return {"id": 9, "qualityProfileId": _prof["p"]} if path.startswith("/api/v3/movie/") else [{"id": 4, "name": "Mine"}, {"id": 7, "name": hunter.HELPER_PROFILE}]
_oa, _op = hunter.http_pool.arr_req, hunter._push
hunter.http_pool.arr_req, hunter._push = _rad, lambda arr, r, x: (_prof["p"] == 7, [], {})
_fm = {"id": 9, "qualityProfileId": 4, "tmdbId": 1}
_cf = lambda n: f"Custom Formats  have score {n} below Movie's profile minimum 100"
check("a film in any version", (hunter._film_any_version(_fm, [({"title": "A"}, [_cf(0)], "A.raw")]), list(_calls), _prof["p"], hunter._film_any_version(_fm, [({"title": "B"}, [_cf(-10000)], "B")]), hunter._film_any_version(_fm, [({"title": "C"}, ["Unknown Movie"], "C")])), (arrs.pushed_as("A", "A.raw") if "arrs" in globals() else hunter.arrs.pushed_as("A", "A.raw"), [7, 4], 4, None, None))
hunter.http_pool.arr_req, hunter._push = _oa, _op
from matcher import engine as _en
_oc, _osr = (_en.clients.shoko_ensure_anidb_series, _en.clients.shoko_list_episodes), _en.clients.shoko_search_series
_en.clients.shoko_search_series = lambda q, local_only=True, cache=None: [{"anidb_id": 130, "title": "Otaku no Video", "shoko_id": 77}]
_en.clients.shoko_ensure_anidb_series = lambda aid, cache=None: (77, "Otaku no Video")
_en.clients.shoko_list_episodes = lambda sid, cache=None: [{"episode_id": 1, "title": "Otaku no Video 1982", "type": "Episode", "number": 1, "duration_min": 50}, {"episode_id": 2, "title": "1985 More Otaku no Video", "type": "Episode", "number": 2, "duration_min": 50}]
_ot = lambda t, d=46.5: (_en._entry_in_the_title({"title": "Genshiken", "episodes": [{"title": t, "season": 0}]}, [{"anidb_id": 130, "title": "Otaku no Video"}, {"anidb_id": 9, "title": "Eiken"}], {"duration_min": d}) or [0, {"episode_id": None}])[1]["episode_id"]
check("a special of another entry", [_ot("More Otaku no Video 1985"), _ot("More Otaku no Video 1985", 5), _ot("Otaku Talk")], [2, None, None])
(_en.clients.shoko_ensure_anidb_series, _en.clients.shoko_list_episodes), _en.clients.shoko_search_series = _oc, _osr
_oe = audit.evaluate_grab_rules
audit.evaluate_grab_rules = lambda *a, **k: ("blatant", "Release is named for another anime: 'X'") if "Part" in a[1] else ("blatant", "Release says S00E01")
check("asked again after the import", [bool(audit._names_another_anime(r, {"title": "Ace"}, e)) for r, e in (("Ace Part 2 - 07", {"seasonNumber": 1}), ("Ace - 07", {"seasonNumber": 1}), ("Ace Part 2 - 07", {"seasonNumber": 0}))], [True, False, False])
audit.evaluate_grab_rules = _oe
check("too small for the season", [hunter._too_small_for({"title": t, "size": z}, {"runtime": 24}, n) for t, z, n in (("[Unofficial-Batch][HorribleSubs] Ace of Diamond [720p][MKV]", 4895254000, 75), ("[HorribleSubs] Ace of Diamond [720p]", 25e9, 75), ("[Judas] Show S01 [1080p][HEVC x265]", 2e9, 25), ("Old Show Complete DVDRip", 4.4e9, 50))], [True, False, False, False])
_now = 10 ** 9
_gr = lambda res, h: {"pushed_title": "P", "pushed_at": _now - h * 3600, "result": res}
check("what a pack didn't hold", [hunter._gone("sonarr:ep:5", _gr(res, h), _now) for res, h in (("covered by any version (season pack)", 3), ("covered by any version (season pack)", 1), ("sent to Sonarr", 3))], [True, False, False])
from matcher import shifted as _sh
_st = ["Solid as a Solrock", "Vanity Affair", "Where's Armaldo?", "A Cacturne for the Worse"]
_sd = ["2004-10-28", "2004-11-04", "2004-11-11", "2004-11-18"]
_se = [{"id": 100 + k, "seasonNumber": 8, "episodeNumber": 8 + k, "title": t, "airDate": d, "episodeFileId": f} for k, (t, d, f) in enumerate(zip(_st, _sd, (1, 0, 2, 3)))]
_sa = [{"id": k, "type": "Episode", "number": 101 + k, "title": t, "air": d, "titles": {parser.norm_title(t)}} for k, (t, d) in enumerate(zip(_st, _sd))]
_sk = {1: [dict(_sa[0], all=_sa)], 2: [dict(_sa[1], all=_sa)], 3: [dict(_sa[2], all=_sa)]}
_sf = {k: {"id": k} for k in (1, 2, 3)}
check("one slot off", [(f["id"], e["episodeNumber"], to["episodeNumber"]) for f, e, to, me in _sh.plan_series(_se, _sf, _sk)], [(2, 10, 9), (3, 11, 10)])
check("nothing off", _sh.plan_series(_se, _sf, {1: [dict(_sa[0], all=_sa)], 2: [dict(_sa[2], all=_sa)], 3: [dict(_sa[3], all=_sa)]}), [])
# ---- lessons of the whole-library exam (45,090 files AniDB's hash knows)
_om = [("The Summer", 61.0, 1), ("Afro Samurai: Resurrection", 100, 1)]
check("one common word is no film", [audit._is_another_you_have(n, m, "Air", t, _om) for n, m, t in (("[Doki] Air in Summer - Universe [720p]", None, "Air in Summer - Universe"), ("The.Summer.2023.1080p.WEB-DL", None, "Special"))], [None, "The Summer"])
check("an underscored name", [parser.parse_anime_filename(n)["episode"] for n in ("[WHW]_Bubblegum_Crisis_Tokyo_2040_15_[DVD.H264.AC3].mkv", "[Virtuality].Onii-sama.e-.17.BD.10-bit.1448x1080.x265.mkv")], [15, 17])
_ge = lambda t, s_, e_, a_=None, d="1998-01-01": [{"season": s_, "episode": e_, "absolute": a_, "title": t, "air_date": d}]
check("the release names the episode itself", [bool(audit.evaluate_grab_rules("sonarr", r, "Pokémon", target_year=1997, episodes=ep)[1]) for r, ep in (
    ("[Anime Time] Pokemon - 035 - The Bridge Bike Gang.mkv", _ge("The Bridge Bike Gang", 1, 36, 36)), ("[Anime Time] Pokemon - 035 - Another Name.mkv", _ge("The Bridge Bike Gang", 1, 36, 36)))], [False, True])
check("one audio track is no doubt about the episode", [_en._blocking(w) for w in ("Dual-Audio regression: filename/release claims Dual-Audio but MediaInfo only found 1 audio stream (['ja'])", "Release ep #7 disagrees; Dual-Audio regression: x", "")], ["", "Release ep #7 disagrees", ""])
check("short specials of another length", [bool(_en._short_and_off({"duration_min": d}, l)) for d, l in ((4.3, 1), (1.4, 4), (2.6, 3), (5.2, 5), (24, 25))], [True, True, False, False, False])
check("a longer episode than listed", [bool(_en._check_runtime_flag({"duration_min": d}, l)) for d, l in ((23.4, 5), (4.4, 45), (24, 25), (7, 5))], [True, True, False, False])
_fe = [{"episode_id": n, "number": n, "type": "Episode", "title": f"Movie {n}", "air_date": f"{y}-06-15", "duration_min": m, "has_file": False} for n, y, m in ((1, 2017, 45), (2, 2019, 55), (3, 2021, 50))]
check("a film by its number", [(_en._numbered_film({"title": t, "year": y}, _fe, {"duration_min": m}) or {}).get("number") for t, y, m in (("Girls und Panzer das Finale: Part 2", 2019, 55.0), ("Girls und Panzer das Finale: Part 2", 2021, 50), ("Girls und Panzer der Film", 2017, 45), ("Girls und Panzer das Finale: Part III", 2021, 48.3))], [2, None, None, 3])
_sl = (clients.shoko_list_episodes, _en._match_by_lists)
_star = [{"episode_id": 60 + n, "number": n, "type": "Episode", "title": f"STAGE-{n}", "air_date": "", "duration_min": 17, "has_file": False} for n in (1, 2, 3)]
clients.shoko_list_episodes = lambda sid, **k: _star
_en._match_by_lists = lambda h, *a, **k: ({"series_id": 5, "episode_ids": [60 + h["episodes"][0]["episode"]], "confidence": 99, "meta_flag": "", "episode_label": "x", "reason": "r"}, False)
_sm = lambda d: (_en._several_in_one({"episodes": [{"episode": n} for n in (1, 2, 3)]}, [], "x", None, None, {"duration_min": d}, None) or {}).get("episode_ids")
check("three specials in one file", [_sm(50.2), _sm(17.5)], [[61, 62, 63], None])
clients.shoko_list_episodes, _en._match_by_lists = _sl
_sr = (http_pool.arr_req, audit._wait_sonarr_cmd); _rc, _lim = [], []
def _rreq(app, method, path, payload=None, timeout=20):
    _rc.append((method, path, payload))
    return {"id": 9} if path.endswith("command") else [{"id": 1, "hasFile": True, "monitored": False}, {"id": 2, "hasFile": True, "monitored": True}, {"id": 3, "hasFile": False, "monitored": False}]
http_pool.arr_req = _rreq
audit._wait_sonarr_cmd = lambda i, t=180: _lim.append(t) or "completed"
_r1 = audit._rescan_after_moves(5, 71, {1: True, 2: False, 3: True})
audit._wait_sonarr_cmd = lambda i, t=180: "timeout"
_r2 = audit._rescan_after_moves(5, 71, {1: True})
check("Sonarr gets time for many moved files", [_r1, _r2, _lim[0] > 2000, [c[2] for c in _rc if c[0] == "PUT"]], [True, False, True, [{"episodeIds": [1], "monitored": True}, {"episodeIds": [2], "monitored": False}]])
http_pool.arr_req, audit._wait_sonarr_cmd = _sr
check("the AI sees how long an episode is", [_en._ep_line({"episode_id": 7, "type": "Special", "number": 2, "title": "T", "air_date": "2005-08-26", "duration_min": 4.3}), _en._ep_line({"episode_id": 7, "type": "Episode", "number": 1, "title": "T", "air_date": "", "has_file": True})], ["7|S2|T|2005-08-26|4min|EMPTY", "7|E1|T||HAS_FILE"])
_wr = lambda q, sc=0: {"quality": {"quality": {"id": q}}, "customFormatScore": sc}
_we = [{"hasFile": True, "episodeFileId": 1}, {"hasFile": True, "episodeFileId": 1}, {"hasFile": True, "episodeFileId": 2}, {"hasFile": False}]
_wf = {1: (1, 0), 2: (7, 100)}   # an SDTV file (two episodes) and a Blu-ray
check("a pack over files you have", [hunter._would_replace(_wr(9), _we, _wf, [1, 9, 7]), hunter._would_replace(_wr(7, 50), _we, _wf, [1, 9, 7]), hunter._would_replace(_wr(7, 100), _we, _wf, [1, 9, 7]), hunter._would_replace(_wr(1, -10), _we, _wf, [1, 9, 7])], [1, 1, 2, 0])
_sf = (clients.shoko_search_series, clients.shoko_list_episodes)
clients.shoko_search_series = lambda q, **k: [{"series_id": 1, "name": "Urusei Yatsura", "anidb_id": 384}, {"series_id": 2, "name": "Other Show"}]
clients.shoko_list_episodes = lambda sid, **k: [{"episode_id": 9, "type": "Episode", "number": 9, "title": "Catch The Heart", "air_date": "1989-12-27", "duration_min": 30.0, "has_file": False}]
_ff = lambda t, y, d: (_en._film_in_a_series({"title": t, "year": y}, {"duration_min": d}) or [0, {}])[1].get("number")
check("a film that is an OVA episode", [_ff("Urusei Yatsura: Catch the Heart", 1989, 26.4), _ff("Urusei Yatsura: Catch the Heart", 1995, 26.4), _ff("Urusei Yatsura: Catch the Heart", 1989, 90), _ff("Lum: Catch the Heart", 1989, 26.4)], [9, None, None, None])
clients.shoko_search_series, clients.shoko_list_episodes = _sf
_h1 = [{"season": 1, "episode": 1, "absolute": 1, "title": "A Boy Setting Out for a Journey", "air_date": "1999-10-16"}]
_fo = lambda t, n, e=_h1: bool(audit._film_or_other_part(t, e, n, n + " " + e[0]["title"]))
check("a film or another part is no episode", [_fo("[Koten_Gars] Hunter x Hunter -The Movie 1- Phantom Rouge [JP.BD][Hi10][1080p]", "Hunter x Hunter"), _fo("[Judas] Hunter x Hunter (1999) - 01 [DVD]", "Hunter x Hunter"),
      _fo("[PrinceOtaku] Lupin III (IV) - Episode 06 - Venice of the Dead [1080p]", "Lupin III"), _fo("[X] Lupin III (II) - 06", "Lupin III", [{"season": 2, "episode": 6, "title": "x"}]), _fo("[X] The Movie Show - 01", "The Movie Show")], [True, False, True, False, False])
_hv = {"releaseGroup": "WHW", "quality": {"quality": {"resolution": 480}}}
check("upgrades worth it", [bool(hunter._poor_upgrade({"title": t, "size": z}, h, 24)) for t, z, h in (('"Bubblegum Crisis Tokyo 2040 - 01 - [WHW](fdf649b7).par2" (Dual Audio)', 4e8, _hv), ("[Koten_Gars] Show - 01 [1080p]", 12.7e9, _hv), ("[sgt] Show - 01 [1080p]", 1.5e9, _hv), ("[WHW] Show - 01 [1080p]", 1.5e9, _hv))], [True, True, False, False])
check("a group of another language", [hunter._foreign_only(t) for t in ("Hunter.x.Hunter.S01E23.1080p.NF.WEB-DL.DDP2.0.x264.DUAL-sh4down", "Show.S01E01.1080p.CR.WEB-DL.DUAL.AAC2.0.H.264-VARYG")], [True, False])
from matcher import shifted
_lt = lambda n, t, air="": {"id": n, "type": "Episode", "number": n, "title": t, "titles": {parser.norm_title(t)}, "air": air}
_la = [_lt(56, "To Terra"), _lt(57, "The Kummel Incident", "1994-08-03"), _lt(59, "The Past, the Present & the Future"), _lt(62, "A Cascade of Blood")]
_le = [{"id": n, "seasonNumber": 3, "episodeNumber": n, "title": t, "airDate": d, "episodeFileId": f} for n, t, d, f in ((2, "To Terra", "1994-07-01", 12), (3, "The Kümmel Incident", "1994-07-01", 0), (5, "The Past, the Present & the Future", "1994-08-01", 15), (8, "A Cascade of Blood", "1994-08-01", 18))]
_lk = {12: [dict(_la[2], all=_la)], 15: [dict(_la[3], all=_la)], 18: [dict(_la[1], all=_la)]}
check("a scramble without days", sorted((a["episodeNumber"], b["episodeNumber"]) for _, a, b, _ in shifted.plan_series(_le, {n: {"id": n} for n in (12, 15, 18)}, _lk)), [(2, 5), (5, 8), (8, 3)])
check("asked again after the import", [bool(audit._names_another_anime(r, {"title": "Hunter x Hunter", "year": 1999}, {"seasonNumber": 1, "episodeNumber": 1, "absoluteEpisodeNumber": 1, "title": "A Boy", "airDate": "1999-10-16"}))
      for r in ("[Koten_Gars] Hunter x Hunter -The Movie 1- Phantom Rouge [1080p]", "[Judas] Hunter x Hunter (1999) - S01E01 [DVD]")], [True, False])
_ru = {"series_name": "Squid Girl", "episode_label": "Episode 1 - Music Video", "episode_ids": [1], "confidence": 80, "meta_flag": "wrong_metadata"}
_sp0 = {"arr": "sonarr", "episodes": [{"season": 0, "episode": 6}]}
check("a doubtful special gets a second look", [_en._doubtful(_ru, _sp0), _en._doubtful(_ru, {"arr": "sonarr", "episodes": [{"season": 1, "episode": 6}]}), _en._doubtful(dict(_ru, meta_flag="", confidence=99), _sp0), _en._doubtful(_ru, {"arr": "radarr"})], [True, False, False, True])
_so = lambda e, c, f="": _en._second_opinion(_ru, {"episode_ids": e, "confidence": c, "meta_flag": f, "reason": "x"})["episode_ids"]
check("who wins the second look", [_so([2], 100), _so([2], 60), _so([2], 100, "wrong_metadata"), _so([], 0), _so([1], 100)], [[2], [1], [1], [1], [1]])
check("and it waits for you", _en._sure_ai_match(0, dict(_en._second_opinion(_ru, {"episode_ids": [2], "confidence": 100, "reason": "x", "source": "AI Agent"}), _file="a - S00E06.mkv")), False)
_pv = {(5, 1): ("T", "Special 1 - No Way", "", "No Way", False), (5, 2): ("T", "Special 2 - You Mustn't", "", "You Mustn't", False), (5, 3): ("T", "Episode 2 - x", "", "x", False)}
check("two shorts in one file", [bool(_en._pair_hint(5, [1], _pv, {(5, 1): 12.0, (5, 2): 12.0, (5, 3): 12.0}, {"duration_min": d})) for d in (23.9, 12.1, 40)], [True, False, False])
_mh = [dict(_lt(27, "The Black Dance / The Last Supper", "2010-01-27"), type="Special"), dict(_lt(28, "Mai Hime vs. Mai Otome", "2010-01-27"), type="Special")]
_me = [{"id": n, "seasonNumber": 0, "episodeNumber": n, "title": t, "airDate": "2010-01-27", "episodeFileId": n} for n, t in ((27, "The Black Dance / The Last Supper"), (28, "Mai Hime vs. Mai Otome"))]
check("specials under each other's names", sorted((a["episodeNumber"], b["episodeNumber"]) for _, a, b, _ in shifted.plan_series(_me, {27: {}, 28: {}}, {27: [dict(_mh[1], all=_mh)], 28: [dict(_mh[0], all=_mh)]})), [(27, 28), (28, 27)])
_mh = [dict(_lt(21, "Fuuka's Secret", "2005-08-26"), type="Special"), dict(_lt(22, '"At the Obsidian Shrine" Kanzaki Reito', "2005-08-26"), type="Special"), dict(_lt(23, "Natsuki Tells of Shizuru", "2005-08-26"), type="Special")]
_me = [{"id": n, "seasonNumber": 0, "episodeNumber": n, "title": t, "airDate": "2005-08-26", "episodeFileId": n} for n, t in ((21, "The Obsidian Palace: Kanzaki Reito"), (22, "Natsuki Tells of Shizuru"), (23, "Fuuka's Secret"))]
check("the last file of a round of swaps", sorted((a["episodeNumber"], b["episodeNumber"]) for _, a, b, _ in shifted.plan_series(_me, {21: {}, 22: {}, 23: {}}, {n: [dict(_mh[n - 21], all=_mh)] for n in (21, 22, 23)})), [(21, 23), (22, 21), (23, 22)])
from matcher import selfdoubt
_ge = [{"episode_id": n, "type": "Episode", "number": n, "title": t, "air_date": d, "duration_min": 25.5} for n, t, d in ((37, "Bet Everything on the Wings of Life!", "1976-06-13"), (38, "A Tearful Connection with Hikaru!", "1976-06-20"), (39, "A Surprise Assault Triggered by Vega", "1976-06-27"))]
_al = lambda me, so, name, m=25.5, ent=_ge, **k: len(selfdoubt.alarms(me, so, ent, name, m, **k))
check("what speaks against a sure match", [
    _al(_ge[1], {"season": 1, "title": "Darkness Makers", "air_date": "1976-06-20"}, "UFO Robo Grendizer 39"),
    _al(_ge[1], {"season": 1, "title": "A Tearful Connection with Hikaru", "air_date": "1976-06-20"}, "UFO Robo Grendizer - 38"),
    _al(_ge[1], {"season": 1, "title": "A Tearful Connection with Hikaru", "air_date": "1976-06-20"}, "UFO Robo Grendizer - 138"),
    _al(_ge[1], {"season": 1, "title": "A Tearful Connection with Hikaru", "air_date": "1976-06-20"}, "Show 1x37 - Bet Everything on the Wings of Life!"),
    _al(dict(_ge[1], air_date=""), {"season": 2, "title": "A Tearful Connection with Hikaru", "air_date": "2019-06-20"}, "Episode 9"),
    _al(_ge[1], {}, "Gunbuster The Movie", twins=["Diebuster Movie"])], [1, 0, 0, 1, 1, 1])
_rq = {"series_name": "S", "episode_label": "Episode 38 - x", "episode_ids": [38], "confidence": 99, "meta_flag": "", "source": "AniBridge+Arr", "reason": "r", "_alarms": ["the release calls itself episode 39"]}
_sq = lambda e, c, f="": (lambda m: (m["episode_ids"], m["confidence"], m.get("meta_flag") or "", "_alarms" in m))(_en._second_opinion(_rq, {"episode_ids": e, "confidence": c, "meta_flag": f, "reason": "x"}))
check("a sure match with an alarm", [_sq([38], 100), _sq([39], 100), _sq([38], 60), _sq([], 0)], [([38], 99, "", False), ([39], 95, "", False), ([38], 80, "wrong_metadata", False), ([38], 80, "wrong_metadata", False)])
_hk = [{"episode_id": n, "type": "Episode", "number": n, "title": t, "air_date": "2019-12-21", "duration_min": d} for n, t, d in ((1, "Land vs Air", 25.0), (2, 'The "Path" of the Ball', 23.0))]
_hw = selfdoubt.alarms(_hk[0], {"season": 0, "title": "Land vs. Air", "air_date": "2019-12-21"}, _hk, "[sam] Haikyuu!! Land vs. Air - 02v3 [BD 1080p FLAC] [0E7AF213]", 23.0)
_hq = _en._second_opinion(dict(_rq, episode_ids=[1], _alarms=_hw), {"episode_ids": [1], "confidence": 100, "reason": "x"})
check("the length outweighs the AI", [len(_hw), selfdoubt.HARD in _hw[0], _hq["confidence"], _hq["meta_flag"]], [1, True, 80, "wrong_metadata"])
from matcher import seadex_upgrade as _sx
_lb = {"files": [{"path": "/N/N - S01E13 - x.mkv", "dual": True}, {"path": "/N/N - S01E01 - x.mkv", "dual": False}]}
check("SeaDex's second choice over a dub you have", [_sx._has_dub_already(t, _lb) for t in ("[LostYears] N - S01E13 (WEB 1080p)", "[LostYears] N - S01E01 (WEB 1080p)", "[LostYears] N S01 (WEB)")], [True, False, False])
_pw = [{"episode_id": n, "type": "Episode", "number": n, "title": t, "air_date": "2000-12-22", "duration_min": 19.5} for n, t in ((1, "Delibird's Dilemma"), (2, "Snorlax Snowman"), (3, "Trouble in Big Town (We The Pichu Brothers)"))]
check("Sonarr names several episodes", [_al(_pw[2], {"season": 0, "title": x, "air_date": "2000-12-22"}, "", 19.5, _pw) for x in ("Pikachu's Winter Vacation (Delibird's Dilemma, Snorlax Snowman, and Trouble in Big Town)", "Trouble in Big Town")], [1, 0])
check("a scene name in one piece", [audit.release_names_other_show(r, {"title": "Lupin III", "alt_titles": []})[0] for r in ("deranged-lupin3rd.s01e06", "deranged-gintama.s01e06")], ["", "warn"])
check("made for another season", [audit._made_for_season(y, o, x) for y, o, x in ((2023, {2002}, {2: {2023}}), (2012, {2002}, {2: {2023}}), (2004, {2002}, {2: {2004}}), (2023, set(), {2: {2023}}))], [2, None, None, None])
_ha = {"releaseGroup": "KG", "quality": {"quality": {"resolution": 480}}, "mediaInfo": {"audioLanguages": "eng/jpn"}}
check("an upgrade keeps the dub", [bool(hunter._poor_upgrade({"title": t, "size": 1e9}, _ha, 24)) for t in ("[Erai-raws] Show - 01 [1080p]", "Show.S01E01.1080p.CR.WEB-DL.DUAL.H.264-VARYG", "[A] Show - 01 [1080p][Dual-Audio]", "Show - S01E01 [Bluray-1080p][EN+JA]-x")], [True, False, False, False])
_bf = lambda *ns: [{"path": str(n), "episodes": [{"id": n}] if n else []} for n in ns]
check("unread extras of a complete pack", [len(hunter._without_bonus(v, {1: {}, 2: {}})) for v in (_bf(1, 2, 0, 0), _bf(1, 0), _bf(1, 1, 2, 0))], [2, 2, 4])
check("a bigger second copy", [audit._better_copy(*x) for x in ((9, True, [(4, True)]), (9, False, [(4, True)]), (9, False, [(4, False)]), (4, True, [(4, False)]))], [True, False, True, False])
_nf = lambda rel, show, e: audit.evaluate_grab_rules("sonarr", rel, show, target_year=1995, episodes=[{"season": 1, "episode": e, "absolute": e, "title": "Reunion", "air_date": "1995-11-24"}])[0]
check("a number far from the episode", [_nf("[Exiled-Destiny]_El_Hazard_The_Wanderers_Ep15v2_(08B51631).mkv", "El Hazard: The Wanderers", 8), _nf("[X] El Hazard The Wanderers - 15 [480p].mkv", "El Hazard: The Wanderers", 15), _nf("[Lulu] Jormungand Perfect Order - 03 [BD Remux 1080p].mkv", "Jormungand", 15) == "blatant"], ["blatant", "", False])
_sd = lambda t: (lambda p: (p["title"], p["season"], p["episode"]))(parser.parse_anime_filename(t))
check("a season number glued to the episode", [_sd("Tetsuwan.Birdy.Decode.2-01.[DVDHD][Dual]")[1:], _sd("Tetsuwan.Birdy.Decode-12.[DVDHD][Dual]")[1:], _sd("[X] Show Episodes 2-05 [1080p]")[1] is None, _sd("[DB] Uchuu Kyoudai - 024 (x265)")[1:],
      hunter._covers("Tetsuwan.Birdy.Decode.2-12.[DVDHD][Dual]", {"seasonNumber": 1, "episodeNumber": 5, "absoluteEpisodeNumber": 5}), hunter._covers("[X] Show 1-12 [1080p]", {"seasonNumber": 1, "episodeNumber": 5, "absoluteEpisodeNumber": 5})],
      [(2, 1), (None, 12), True, (None, 24), False, True])
_st = hunter._season_titles; hunter._season_titles = lambda ser: {"star blazers the bolar wars": 3}
check("a part glued to the episode", _sd("[Erai-raws].Diamond.no.Ace-Act.II.Second.Season.Part.2-07.[1080p.CR.WEB-DL]")[1:], (None, 7))
from matcher import engine as _eng
_gs = [{"episode_id": i, "type": "Special", "number": i, "title": f"Amuro Can't Go Home ({i})", "duration_min": 0.7} for i in (1, 2, 3, 4)] + [{"episode_id": 9, "type": "Special", "number": 9, "title": "Solomon Holiday (Part 1)", "duration_min": 4.0}]
check("parts in one file", [[e["episode_id"] for e in r] for r in _eng._part_runs(_gs, 2.6)], [[1, 2, 3, 4]])
check("closest entries", [(s_, [e["episode_id"] for e in es]) for s_, es, _w in _eng._close_to_file([(7, _gs)], "Solomons Holiday Prequel", 3.6)][:1] + [(s_, [e["episode_id"] for e in es]) for s_, es, _w in _eng._close_to_file([(7, _gs)], "Amuro cant go back", 2.6)][:1],
      [(7, [9]), (7, [1, 2, 3, 4])])
check("lengths as AniDB rounds them", [_eng._length_fits(*x) for x in ((23.7, 25), (3.6, 4), (20, 25), (1.2, 4), (24, None))], [True, True, False, False, False])
_yo = "I.May.Be.a.Guild.Receptionist.but.Ill.Solo.Any.Boss.to.Clock.Out.on.Time.S01E06.I.May.Be.Silver.Swords.Back.Attacker.but.Im.Gonna.Catch.the.Jerk.Who.Started.That.Rumor.1080p"
check("a title in pieces", [hunter._special_match(t, {"title": "On That Back"}, n, "Yona of the Dawn") for t, n in ((_yo, False), ("Yona.of.the.Dawn.On.That.Back.1080p", True), ("[X] Akatsuki no Yona - On That Back [1080p]", False))]
      + [audit._carries_title(_yo, "On That Back", "Yona of the Dawn")], [False, True, True, False])
_ll = {"title": "Love Live! Nijigasaki High School Idol Club"}
check("the show's name is no concert", [hunter._extra_kind({"title": t, "runtime": rt}, _ll) for t, rt in (("Love Live! Nijigasaki High School Idol Club OVA - NEXT SKY", 30), ("Love Live! Nijigasaki High School Idol Club 1st Live", 120),
      ("Love Live! Nijigasaki High School Idol Club Chibi 1", 5), ("Chapter 1 - Intro", 3), ("Love Live! Live Action Movie", 25), ("Road to the Top Part 2 - A Glorious Stage", 25), ("Promo 1", 1))], ["", "maybe", "sure", "", "sure", "maybe", "sure"])
check("an OAD by its description", [bool(hunter._RE_BUNDLED.search(t)) for t in ("The 17th volume of the manga will bundle an original anime DVD.", "OVA coming with 6th vol. limited edition of Sekirei", "Recap of season 1.", "Bonus from BD/DVD volume 4")], [True, True, False, False])
check("old questions are shared out", _eng._share_out([(n,) for n in (5, 1, 2, 3, 4)], {1, 2, 3, 4}), ([(5,), (1,), (2,)], [3, 4]))
_g0 = {"seasonNumber": 1, "episodeNumber": 8, "absoluteEpisodeNumber": 8, "series": {"seasons": [{"seasonNumber": n} for n in (0, 1, 2)]}}
check("a season said in words", [hunter._covers(t, e) for t, e in (("[Cleo]Mobile.Suit.Gundam.00.Second.Season.-.08.Dual.Audio.10bit.BD1080p.x265", _g0), ("[Cleo] Mobile Suit Gundam 00 - 08 [BD]", _g0),
      ("[X] Show 2nd Season - 08 [1080p]", dict(_g0, series={"seasons": [{"seasonNumber": 1}]})), ("K-On! [S1 [Dual Audio] + S2 [Triple Audio] + OVAs][Complete]", _g0), ("[X] Show S1 [BD]", _g0), ("[Anime Time] Show (Season 01 Season 02) [BD]", _g0), ("[X] Show Season 1 (S01) [BD]", _g0))], [False, True, True, False, True, False, True])
check("a title that ends in a number", [hunter._title_of_its_own(t) for t in ("hidamari sketch x 365", "darker than black 2")], [True, False])
check("one episode named like a season", [hunter._single_as_pack({"title": t, "size": z}, 24) for t, z in (("Souten No Ken S2 Death Sentence! The Fallen Palm", 3e8), ("Souten No Ken S2 [BD]", 9e9), ("Show S02E05", 3e8))], [True, False, False])
check("Sonarr's titles of a season", hunter._scene_titles({"title": "Hamatora", "seasons": [{"seasonNumber": n} for n in (0, 1, 2)], "alternateTitles": [{"title": "Re Hamatora", "seasonNumber": None, "sceneSeasonNumber": 2},
      {"title": "Hamatora The Animation", "seasonNumber": -1}, {"title": "Both", "sceneSeasonNumber": 1}, {"title": "Both", "sceneSeasonNumber": 2}, {"title": "Hamatora", "sceneSeasonNumber": 2}]}), {"re hamatora": 2})
check("a group without brackets", [parser.bracket_group(t) for t in ("AsukaRaws Seihantai na Kimi to Boku - 24 WEB-DL", "[X] Show - 01", "Show Subs - 01", "Erai-raws Show - 01")], ["[AsukaRaws] Seihantai na Kimi to Boku - 24 WEB-DL", "[X] Show - 01", "Show Subs - 01", "Erai-raws Show - 01"])
_rl = [{"tvdbId": 1, "title": "Ranma ½", "year": 1989, "lastAired": "1992-09-25", "alternateTitles": []}, {"tvdbId": 2, "title": "Ranma ½ (2024)", "year": 2024, "lastAired": "2026-12-20", "alternateTitles": []},
       {"tvdbId": 3, "title": "Those Obnoxious Aliens", "year": 1981, "lastAired": "1986-03-19", "alternateTitles": [{"title": "Urusei Yatsura"}]}, {"tvdbId": 4, "title": "Urusei Yatsura (2022)", "year": 2022, "lastAired": "2024-06-20"}]
check("the remake is meant", [audit._remake_meant(t, y, i, _rl) for t, y, i in (("[REMUX AV1 (WD)] [HE-AAC] Ranma ½ S02 (2025) NF [1080p]", 2025, 1), ("[EMBER] Urusei Yatsura (2024) S02E17 [1080p]", 2024, 3), ("Urusei.Yatsura.1981.S03E31.BluRay", 1981, 3),
      ("[EMBER] Urusei Yatsura (2024) S02E17 [1080p]", 2024, 4), ("meow - Ranma ½ (1989) - S07E07 Kiss", 1989, 1), ("Other Show (2025) S02", 2025, 1))], [2024, 2022, None, None, None, None])
_ul = [{"tvdbId": 1, "title": "Those Obnoxious Aliens", "year": 1981, "alternateTitles": [{"title": "Urusei Yatsura"}], "seasons": [{"seasonNumber": 2, "statistics": {"totalEpisodeCount": 52}}]},
       {"tvdbId": 2, "title": "Urusei Yatsura (2022)", "year": 2022, "seasons": [{"seasonNumber": 2, "statistics": {"totalEpisodeCount": 23}}]}]
_ue = [{"seasonNumber": 1, "episodeNumber": 10, "title": "Pitter-Patter Christmas Eve"}, {"seasonNumber": 1, "episodeNumber": 20, "title": "Sleeping in Class on a Wonderful Spring Day / Peach Blossom Poetry Contest"}]
_ob = lambda t, sn, n, title: audit._other_by_its_name(t, [{"season": sn, "episode": n, "title": title}], {"tvdb_id": 1}, _ul, _ue)[:34]
check("a name that gives it away", [_ob("[New-raws] Urusei Yatsura S2E01-23 [1080p] [ENG].mkv", 2, 15, "Bottled Letter"), _ob("[X] Urusei Yatsura S2 (01-52) [1080p]", 2, 15, "Bottled Letter"),
      _ob("Urusei.Yatsura.S01E20.Pitter-Patter.Christmas.Eve.Part.2.EAC3.2.0.1080p.BluRay.x265-IVY", 1, 20, _ue[1]["title"]), _ob("Urusei.Yatsura.S01E10.Pitter-Patter.Christmas.Eve.1080p.BluRay.x265-IVY", 1, 10, _ue[0]["title"]),
      _ob("Urusei.Yatsura.S01E20.Peach.Blossom.Poetry.Contest.1080p", 1, 20, _ue[1]["title"])],  
      ["The release is the show of the sam", "", "The release's name has the title o", "", ""])
_nl = [{"tvdbId": 1, "title": "Magical Girl Lyrical Nanoha", "year": 2004, "alternateTitles": [{"title": "Mahou Shoujo Lyrical Nanoha"}], "seasons": []},
       {"tvdbId": 2, "title": "Magical Girl Lyrical NANOHA EXCEEDS Gun Blaze Vengeance", "year": 2026, "seasons": []}]
check("short for another show", [bool(audit._other_by_its_name(t, [{"season": 1, "episode": 10, "title": "Oaths"}], {"tvdb_id": 1}, _nl, [])) for t in ("[Lazyleido].Mahou.Shoujo.Lyrical.Nanoha.EXGV.-.10.[S01E10].-.[WEB.1080p.HEVC.E-AC3]",
      "[Kirika].Mahou.Shoujo.Lyrical.Nanoha.As.2005-S02E05.[BD.1080p.AV1]", "[X] Mahou Shoujo Lyrical Nanoha - 10 [BD]")], [True, False, False])
_kq = (audit.http_pool.arr_req, audit._names_another_anime, audit.blocklist_arr_queue_item); _gone = []
audit.http_pool.arr_req = lambda *a, **k: {"records": [{"id": 7, "downloadId": "A", "title": "Show - Other Arc"}, {"id": 8, "downloadId": "B", "title": "Show"}]}
audit._names_another_anime = lambda rel, s, ep: "other" if "Other" in rel else ""
audit.blocklist_arr_queue_item = lambda t, queue_id=None, **k: _gone.append(queue_id)
_ks = set()
check("a wrong pack leaves the queue first", [audit._stop_wrong_pack({"downloadId": d}, {"title": "Show"}, _ks) for d in ("A", "A", "B", "", "C")] + _gone, [True, False, False, False, False, 7])
audit.http_pool.arr_req, audit._names_another_anime, audit.blocklist_arr_queue_item = _kq
_nq = (audit._anidb_titles, audit.animedb.lookup_title, audit.hunter_entries)
audit._anidb_titles, audit.hunter_entries = (lambda i: ["Jigoku Sensei Nube"]), (lambda s: {2100})
audit.animedb.lookup_title = lambda t, limit=8: [{"title": "Jigoku Sensei Nube", "year": 1996, "type": "TV", "anidb_id": 2100}, {"title": "Jigoku Sensei Nube (2025)", "year": 2025, "type": "TV", "anidb_id": 18767}] if t == "jigoku sensei nube" else []
_nb = [{"tvdbId": 1, "title": "Hell Teacher Nube", "year": 1996, "lastAired": "1997-08-07"}]
check("the remake by AniDB's name", [audit._remake_meant(r, y, 1, _nb) for r, y in (("[Erai-raws] Jigoku Sensei Nube (2025) - 04 [1080p]", 2025), ("[X] Jigoku Sensei Nube (1996) - 04", 1996), ("[X] Jigoku Sensei Nube (2010) - 04 [BD]", 2010))], [2025, None, None])
audit._anidb_titles, audit.animedb.lookup_title, audit.hunter_entries = _nq
_dz = {"tvdbId": 0, "alternateTitles": [{"title": "Digimon Adventure", "sceneSeasonNumber": 1}, {"title": "Digimon Adventure 02", "sceneSeasonNumber": 2}, {"title": "Show 86", "sceneSeasonNumber": -1}]}
check("a season's title that ends in a number", [hunter._own_title_season(x, _dz) for x in ("[Rodododgy] Digimon Adventure 02 - 07v2 (BD 720p) [089621D6]", "[X] Digimon Adventure - 07 [720p]", "[X] Digimon Adventure 02 [720p]", "[X] Show 86 - 03")], [2, None, None, None])
check("instalment before the year", hunter._small_numbers("Pretty.Guardian.Sailor.Moon.Cosmos.The.Movie.Part.1.2023.1080p.NF.WEB-DL.DUAL.DDP5.1.H.264-Kitsune.mkv"), {1})
_dl = [{"tvdbId": 1, "title": "Digimon: Digital Monsters", "year": 1999, "lastAired": "2001-03-25", "alternateTitles": [{"title": "Digimon Adventure"}], "seasons": []}]
_kl = [{"tvdbId": 1, "title": "Love Idol Club", "year": 2020, "alternateTitles": [{"title": "Love Gakuen School Idol Doukoukai"}], "seasons": []}]
_lk, _lo = audit.animedb.lookup_title, audit.animedb.longer_titles
audit.animedb.lookup_title = lambda t, limit=8: [{"title": "Digimon Adventure:", "year": 2020, "type": "TV", "episodes": 67, "anidb_id": 15358}] if t == "digimon adventure" else []
audit.animedb.longer_titles = lambda t, limit=80: [{"title": "Kanketsu-hen", "year": 2024, "anidb_id": 99}]
check("a simulcast group has the remake", [bool(audit._other_by_its_name(t, [{"season": 1, "episode": 5, "title": "Kabuterimon"}], {"tvdb_id": 1}, _dl, [])) for t in (
      "[HorribleSubs] Digimon Adventure  - 05 [1080p]", "[HorribleSubs].Digimon.Adventure..-.05.[1080p]", "[Keyword] Digimon Adventure - 05 [720p BD]", "[HorribleSubs] Digimon Adventure (1999) - 05 [1080p]", "[Erai-raws] Digimon Adventure - S01E05 - 1080p AMZN WEBRip")], [True, True, False, False, True])
check("two names of one show", [bool(audit._other_by_its_name(t, [{"season": 2, "episode": 6, "title": "X"}], {"tvdb_id": 1}, _kl, [])) for t in (
      "Love.Idol.Club.Love.Gakuen.School.Idol.Doukoukai.S02E06.2022.1080p.WEB-DL", "Love.Idol.Club.Some.Entirely.Other.Story.S02E06.1080p.WEB-DL")], [False, True])
audit.animedb.lookup_title, audit.animedb.longer_titles = _lk, _lo
check("a season tag and a number in the title", [hunter._covers(t, {"seasonNumber": sn, "episodeNumber": 2, "absoluteEpisodeNumber": 2}) for t, sn in (("[B00BA] My Little Sister Can't Be This Cute S2 (BD Remux 1080p x264 8-bit PCM) | Oreimo 2 | Ore no Imouto", 1),
      ("[X] Show S1 (BD 1080p)", 1), ("[X] Show S01E02 (BD 1080p)", 1))], [False, True, True])
check("a special's title as the show's name", [hunter._title_only_in_front(t, {"title": ti}) for t, ti in (("Star.Blazers.2199.Space.Battleship.Yamato.2202.Warriors.of.Love.S02E13.2017.1080p", "Space Battleship Yamato 2202: Warriors of Love"),
      ("Scissor.Seven.S01E12.King.of.Chicken.Part.I.1080p", "King of Chicken (Part I)"), ("Show.S00E03.Warriors.of.Love", "Warriors of Love"))], [True, False, False])
check("an indexer's own S01", [hunter._own_title_season(t, {}) for t in ("[Henshin-Man] Star Blazers S01  - The Bolar Wars 1-25 (Complete)(Eng Dub)", "Star Blazers S01 1-26 (Eng Dub)", "Star.Blazers.S01E05.The.Bolar.Wars")], [3, None, None])
hunter._season_titles = _st
check("release groups", [hunter._release_group_of(t) for t in ("[Moozzi2] Yawara! - 05", "Yawara - 005 (DVD 480p) (NakamaSub)", "Yawara.S01E05.DVD.x264-GRP.mkv", "Yawara 5")], ["moozzi2", "nakamasub", "grp", "yawara 5"])
hunter._season_titles = _ost
check("a group's shorthand", [audit._group_shorthand(n, ["Yowamushi Pedal"]) for n in ("anihls-yow.e18.1080p.webrip.mkv", "anihls-one.e18.mkv", "Yowapeda.S01E18-ANiHLS")], [True, False, False])
_tb = [("Mobile Suit Gundam 00 The Movie: -A Wakening of the Trailblazer-", 120.5), ("Afro Samurai: Resurrection", 100.6)]
check("a special that is another film", [audit._is_another_you_have(n, m, s, t, _tb) is not None for n, m, s, t in (
    ("Mobile Suit Gundam 00 'A wakening of the Trailblazer' [BDremux 1080p]", 120.5, "Mobile Suit Gundam 00", "Tenshitachi no Kiseki (RECAP)"), ("Afro.Samurai.Resurrection.2009.1080p.BluRay.x264-OFT", 100.5, "Afro Samurai", "The Movie (Director's Cut)"),
    ("Afro.Samurai.Resurrection.2009.1080p", 100.5, "Afro Samurai", "Afro Samurai: Resurrection"), ("Afro.Samurai.Resurrection.2009.1080p", 60, "Afro Samurai", "The Movie (Director's Cut)"), ("Afro Samurai The Movie Directors Cut", 100.5, "Afro Samurai", "The Movie (Director's Cut)"))], [True, True, False, False, False])
_nt = [{"duration_min": d, "has_file": False} for d in (15, 15, 20)]
check("by the name alone", [audit._is_another_you_have(n, None, s, t, [("My Hero Academia: World Heroes' Mission", 104.4)]) is not None for n, s, t in (
    ("[VARYG] My Hero Academia S00E01 My Hero Academia World Heroes Mission 1123p", "My Hero Academia", "Save! Rescue Training!"), ("My Hero Academia - S00E01 - Rescue Training", "My Hero Academia", "Save! Rescue Training!"))], [True, False])
check("a film in stories", [engine._segments_of_film(_nt, {"duration_min": m}) for m in (52.1, 15, 90)], [True, False, False])
_ya = [{"number": 1, "title": "TV Special", "duration_min": 92, "has_file": True}, {"number": 2, "title": "Part 1 of 2", "duration_min": 45}, {"number": 3, "title": "Part 2 of 2", "duration_min": 45}]
check("both parts in one file", [(engine._whole_of_parts(_ya, [_ya[1]], {"duration_min": m}) or {}).get("number") for m in (92.1, 45)], [1, None])
check("numbers between underscores", [hunter._file_numbers(n) for n in ("[Exiled-Destiny]_Midori_Days_Ep03v2_", "Space Battleship Yamato 2205 E05")], [{3}, {5}])
check("the text says which language", [_rs.subcheck.english_lines(_srt(x * 10)) for x in (["What are you doing here?", "We have to go with them now.", "Yuri!"], ["O que voce esta fazendo aqui?", "Nos temos que ir com eles agora.", "Para o time!"])], [True, False])
check("only foreign subtitles", [_rs.subcheck._foreign_subs({"mediaInfo": {"subtitles": s, "audioLanguages": a}}) for s, a in (("por/spa", "por/jpn"), ("por/eng", "jpn"), ("", "jpn"), ("por", "eng/jpn"), ("und", "jpn"))], [True, False, False, False, False])
check("a release whose other episodes have no subtitles", [_rs.subcheck._raw_set(x) for x in ("Kai.S02-RMZ", "Other-X", "Clean  (released as: Kai.S02-RMZ)")], [True, False, True])
_rs.subcheck.tracks, _rs.subcheck.check = _ot, _oc; config.DB_PATH = _odb
_we = {n: {"absoluteEpisodeNumber": n, "seasonNumber": 1 if n <= 20 else 2, "episodeNumber": n if n <= 20 else n - 20, "hasFile": n < 5} for n in range(1, 31)}
_wf = lambda cut: [{"path": f"/d/[D] Seiya S{1 if n <= cut else 2:02d}E{n if n <= cut else n - cut:02d} [720p].mkv", "episodes": [], "rejections": [{"reason": "x"}]} for n in range(30, 0, -1)]
_w1, _w2 = _wf(12), _wf(20)
check("a pack cut into its own seasons", [hunter._number_whole_run(_w1, _we, "[D] Seiya (1986) 001-030 [720p]"), [v["episodes"][0]["id"] for v in _w1 if "S02E01" in v["path"]], hunter._number_whole_run(_w2, _we, "[D] Seiya 001-030"), hunter._number_whole_run(_wf(12)[1:], _we, "[D] Seiya 001-030"), hunter._number_whole_run(_wf(12), _we, "[D] Seiya S01")], [True, [13], False, False, False])
_fr = [{"id": 10 * s + e, "seasonNumber": s, "episodeNumber": e, "absoluteEpisodeNumber": a} for s, e, a in ((1, 1, 1), (1, 2, 2), (2, 1, 3), (10, 1, 2), (10, 2, 3), (0, 1, 1))]
check("the first run, not a later series' numbers", [[e["id"] for e in hunter._first_run(_fr, 3) or []], hunter._first_run(_fr, 4)], [[11, 12, 21], None])
from matcher import evidence as _ev2
_mv = ({"stage": "post_hash", "arr_type": "sonarr", "audit_key": "k1", "arr_file_id": 1, "target_label": "S00E01"}, {"target_state": "empty", "link_source": "anidb_hash", "slot": (0, 1), "target_slot": "S00E05"}, ["hash: x", "release: y"], [])
_dl = ({"stage": "post_hash", "arr_type": "sonarr", "audit_key": "k2", "arr_file_id": 2, "target_label": "S00E02"}, {"target_state": "same_episode", "link_source": "anidb_hash", "slot": (0, 2), "target_slot": "S01E02", "repeat": True}, ["hash: x", "duplicate: y"], [])
_d1, _d2 = _ev2.decide([_mv, _dl]), _ev2.decide([_dl])
check("move first, then the proven duplicate", [_d1[0], _d1[3].get("audit_keys"), _d2[0], _d2[1]], ["remap_show", ["k1"], "delete_blocklist_search", 90])
_bry = {"title": "Much Ado About Nothing", "airDateUtc": "2014-09-24T00:00:00Z", "seasonNumber": 0, "episodeNumber": 1, "series": {"title": "Brynhildr in the Darkness", "alternateTitles": [{"title": "Gokukoku no Brynhildr"}]}}
_bm = lambda t: hunter._special_match(t, _bry, False, "Brynhildr in the Darkness")
check("another show's special of the same title", [_bm(x) for x in ("[ToonsHub] Kizuna Much Ado About Nothing (2001) 1080p OV WEB-DL", "[ToonsHub] Kizuna Much Ado About Nothing 1080p", "[A] Much Ado About Nothing (2001)", "[A] Much Ado About Nothing (2014) [BD]", "[A] Gokukoku no Brynhildr - Much Ado About Nothing [BD]", "Much Ado About Nothing 1080p")], [False, False, False, True, True, True])
_ost, hunter._season_titles = hunter._season_titles, lambda ser: {"kinnikuman scramble for the throne": 2} if ser else {}
_kt = ["[Saiko]Kinnikuman Scramble for The Throne 05[x265-HEVC-W2X-Dualsubs].mkv", "[Project Z Scans - Saiko No Fansub] Kinnikuman: Scramble for the Throne Episodes 1-20 (v2 Batch)", "Kinnikuman.Scramble.for.The.Throne.22", "[Project Z Scans, Saiko No Fansub] Kinnikuman - Scramble for the Throne - Episodes 21-25", "[HnG Muscle Subs] Kinnikuman 045 (DVD) [ACDA1C1E]"]
check("a season's own title", [(hunter._own_title_season(t, {"id": 1}), hunter._own_title_number(t)) for t in _kt], [(2, (5, 5)), (2, (1, 20)), (2, (22, 22)), (2, (21, 25)), (None, (45, 45))])
_ke = [{"id": 100 * s + n, "seasonNumber": s, "episodeNumber": n} for s in (1, 2) for n in range(1, 31)]
_kr = [{"title": t, "size": 4e8 * (20 if "1-20" in t else 5 if "21-25" in t else 1), "customFormatScore": 0, "rejections": ["Custom Formats  have score 0 below Series profile minimum 100", "Episode wasn't requested: 1x5"]} for t in _kt]
_kp = hunter._own_title_picks(_kr, 2, {n: 1 for n in range(1, 31)}, _ke, {"id": 1}, set(), lambda r, n: True, 50)
check("own-title packs before singles", [len(_kp), _kp[0][1][0], len(_kp[0][1]), _kp[1][1]], [2, 201, 20, [221, 222, 223, 224, 225]])
_kf = [{"path": f"/d/[Saiko]Kinnikuman Scramble for The Throne {n:02d}[x265].mkv", "size": 3e8, "episodes": [{"id": 100 + n}], "rejections": [{"reason": "Existing file"}]} for n in (5, 6)]
check("own-title whole season", [[i[0], i[-1], len(i)] for _, i in hunter._own_title_picks([dict(_kr[0], title="Kinnikuman Scramble for the Throne  Season 1 [H264]", size=9e9, fullSeason=True, rejections=["Unknown Series"])], 2, {n: 1 for n in range(1, 31)}, _ke, {"id": 1}, set(), lambda r, n: True, 50)], [[201, 230, 30]])
from matcher import animedb as _adb
_sv = (_adb.longer_titles, hunter.config.ttl_cached, hunter.http_pool.shoko_req)
_adb.longer_titles = lambda t, limit=80: [{"type": ty, "anidb_id": a, "episodes": n, "year": y} for a, n, y, ty in ((1271, 39, 1975, "OVA"), (1910, 50, 1991, "TV"), (9, 39, 1975, "TV"))]
hunter.config.ttl_cached = lambda k, t, f: [{"seasonNumber": 2, "episodeNumber": n, "airDate": "1975-05-15"} for n in range(1, 40)]; hunter.http_pool.shoko_req = lambda m, p, **k: {"AirDate": "1975-05-15" if p.endswith("1271") else "1975-10-05"}
check("a season AniDB has as its own anime", [hunter._season_entry({"id": 1, "title": "Getter Robo"}, 2, k) for k in ({955}, {955, 1271})], [1271, None])
_adb.longer_titles, hunter.config.ttl_cached, hunter.http_pool.shoko_req = _sv
from matcher import clients as _cl
_sv2 = (_cl.config.LLM_OPENAI_URL, _cl.check_jellyfin_vram, _cl.unload_ollama, _cl.time, _cl.http_pool._openai_down["until"])
_now = [1000.0]
_cl.time = type("T", (), {"time": staticmethod(lambda: _now[0]), "sleep": staticmethod(lambda n: _now.__setitem__(0, _now[0] + n))})
_cl.config.LLM_OPENAI_URL = "http://x"; _cl.check_jellyfin_vram = lambda force=False: (99999, 1); _cl.unload_ollama = lambda: None; _cl.http_pool._openai_down["until"] = 1060.0
_cl.wait_for_vram_budget()
check("the pause ends when the server is back", _now[0], 1060.0)
_cl.config.LLM_OPENAI_URL, _cl.check_jellyfin_vram, _cl.unload_ollama, _cl.time, _cl.http_pool._openai_down["until"] = _sv2
from matcher import speclinks as _sl
_se = lambda *x: [{"episodeNumber": n, "title": t, "airDate": d} for n, t, d in x]
_gu = _se((1, "Genesis of the Guyver", "1989-09-25"), (2, "Battle of the Guyver", "1989-10-25"), (3, "Mysterious Shadow", "1989-11-25"), (9, "Making of Guyver", "1995-01-01"))
_c1 = {619: {"Title": "The Guyver", "Type": "OVA", "EpisodeCount": 3, "AirDate": "1989-09-25", "EndDate": "1989-11-25"}, 700: {"Title": "Guyver TV", "Type": "TV", "EpisodeCount": 26, "AirDate": "2005-08-06", "EndDate": "2006-02-18"}}
check("specials by count and dates", _sl.link(_gu, _c1, ["Guyver"]), {1: (619, 1, "dates"), 2: (619, 2, "dates"), 3: (619, 3, "dates")})
check("one short: no link", _sl.link(_gu[:2], _c1, ["Guyver"]), {})
_ha = _se(*[(n, f"The Endless Odyssey: {n}", "2002-12-21") for n in range(11, 24)])
check("all on one day", [len(_sl.link(x, {533: {"Title": "Endless Odyssey", "Type": "OVA", "EpisodeCount": 13, "AirDate": "2002-12-21", "EndDate": "2003-12-21"}}, ["Harlock"])) for x in (_ha, _ha[1:], _ha[:5] + _se((40, "x", "2002-12-21")) + _ha[6:])], [13, 0, 0])
_ya = {1956: {"Title": "Final Yamato", "Type": "Movie", "EpisodeCount": 3, "AirDate": "1983-03-19", "EndDate": "1983-03-19"}}
check("a film by its title", [_sl.link(_se((5, "Final Yamato Kanketsuhen", d)), {1956: dict(_ya[1956], Title="Final Yamato Kanketsuhen")}, ["Star Blazers"]) for d in ("1983-07-06", "1990-07-06")], [{5: (1956, 1, "title")}, {}])
check("two entries on the same day: no link", _sl.link(_se((10, "Gentle Breeze", "2010-07-31")), {1: {"Title": "Lost Tower", "Type": "Movie", "EpisodeCount": 1, "AirDate": "2010-07-31"}, 2: {"Title": "Three Wishes", "Type": "Movie", "EpisodeCount": 1, "AirDate": "2010-07-31"}}, ["Naruto"]), {})
_so = (hunter.clients.sonarr_series_list, hunter.mappings.MAPPINGS, hunter._season_entry, hunter.config.ttl_cached)
hunter.config.ttl_cached = lambda k, t, f: f(); hunter.clients.sonarr_series_list = lambda: [{"id": 1, "tvdbId": 112641, "title": "Getter Robo", "seasons": [{"seasonNumber": n} for n in range(4)]}]
hunter.mappings.MAPPINGS = type("M", (), {"refresh_if_needed": lambda self: None, "resolve_episode": lambda self, season=0, **k: [(955, "Episode", [1], "x")] if season == 1 else []})()
hunter._season_entry = lambda ser, sn, known: {2: 1271}.get(sn)
check("the guard knows such a season", [hunter.audit._own_season(112641, x) for x in (1271, 955, 9, None)] + [hunter.audit._own_season(5, 1271)], [2, None, None, None, None])
hunter.clients.sonarr_series_list, hunter.mappings.MAPPINGS, hunter._season_entry, hunter.config.ttl_cached = _so
check("own-title files", [hunter._number_own_title(_kf, {205: {"seasonNumber": 2, "episodeNumber": 5}, 206: {"seasonNumber": 2, "episodeNumber": 6}}, {"id": 1}), [v["episodes"][0]["id"] for v in _kf]], [True, [205, 206]])
hunter._season_titles = _ost
check("names that aren't just a number", [hunter._title_of_its_own(x) for x in ("kinnikuman scramble for the throne", "darker than black 2", "season 2", "dog days 3rd", "guu ova", "aya enishi", "dr stone stone wars", "x 2")], [True, False, False, False, False, True, True, False])
_mm, _sq, _tc = hunter.mappings.MAPPINGS, hunter.http_pool.shoko_req, config.ttl_cached
config.ttl_cached = lambda k, t, f: f()
class _FM:
    def refresh_if_needed(self): pass
    def resolve_episode(self, tvdb_id=None, season=None, episode=None, media_type=None): return [({1: 1930, 2: 2090}[season], "Episode", [1], "x")]
hunter.mappings.MAPPINGS = _FM()
hunter.http_pool.shoko_req = lambda m, p, **k: {"Title": "Kinnikuman", "Titles": []} if "1930" in p else {"Title": "Kinnikuman: Scramble For The Throne", "Titles": [{"Name": "Kinnikuman"}, {"Name": "Muscle"}]}
check("season titles from the mapping", hunter._season_titles({"tvdbId": 990848, "title": "Kinnikuman", "seasons": [{"seasonNumber": n} for n in (0, 1, 2)]}), {parser.norm_title("Kinnikuman: Scramble For The Throne"): 2})
hunter.mappings.MAPPINGS, hunter.http_pool.shoko_req, config.ttl_cached = _mm, _sq, _tc
# ---- v10.163: the direct route
_ds = {"id": 7, "title": "Kinnikuman", "year": 1983, "qualityProfileId": 4, "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}
_de = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "absoluteEpisodeNumber": n, "airDate": "1984-01-01"} for n in range(1, 51)] + [{"id": 200 + n, "seasonNumber": 2, "episodeNumber": n, "absoluteEpisodeNumber": 137 + n, "airDate": "1992-01-01"} for n in range(1, 11)]
_dm = {e["id"]: e for e in _de if e["id"] in (127, 145, 210)}
_dr = lambda t, mb=300, **k: dict({"title": t, "size": mb * 1e6, "protocol": "usenet", "downloadUrl": "u"}, **k)
_ost, hunter._season_titles, _tc = hunter._season_titles, lambda ser: {"kinnikuman scramble for the throne": 2}, config.ttl_cached
config.ttl_cached = lambda k, t, f: f()
_na, hunter._named_for_another = hunter._named_for_another, lambda *a: False
_got = hunter._direct_picks([_dr("[HnG Muscle Subs] Kinnikuman 027 (DVD) [38EF2686]"), _dr("[HnG Muscle Subs] Kinnikuman 027 (DVD-x264) [87AFB86A]", 200), _dr("Kinnikuman - 045 RAW"), _dr("[HnG Muscle Subs] Kinnikuman 045 (DVD) [ACDA1C1E]"),
    _dr("[Project Z Scans] Kinnikuman: Scramble For The Throne Episode 10"), _dr("Kinnikuman Nisei 27"), _dr("[HnG Muscle Subs] Kinnikuman 046 (DVD)"), _dr("Kinnikuman.Perfect.Origin.Arc.S01E10.1080p")], _ds, _dm, _de, {"title": "Kinnikuman", "alt_titles": []}, hunter._Names([]), set())
check("direct picks by number", {i: r["title"][:52] for i, r in sorted(_got.items())}, {127: "[HnG Muscle Subs] Kinnikuman 027 (DVD) [38EF2686]", 145: "[HnG Muscle Subs] Kinnikuman 045 (DVD) [ACDA1C1E]", 210: "[Project Z Scans] Kinnikuman: Scramble For The Thron"})
hunter._season_titles, config.ttl_cached, hunter._named_for_another = _ost, _tc, _na
_st2, _cl2 = {"profile_restore": '{"7": 4}'}, []
_gs, _ss = hunter.db.get_setting, hunter.db.set_setting
hunter.db.get_setting = lambda k, d=None: _st2.get(k, d); hunter.db.set_setting = lambda k, v: _st2.__setitem__(k, v)
hunter.http_pool.arr_req = lambda a, m, p, **k: (_cl2.append(k.get("payload")), {"qualityProfileId": 4})[1]
check("the show gets its own profile back", [hunter.restore_profiles(), _st2["profile_restore"], _cl2[0]["qualityProfileId"]], [True, "{}", 4])
hunter.db.get_setting, hunter.db.set_setting = _gs, _ss
_ko, config.DB_PATH = config.DB_PATH, _tf2.mkdtemp() + "/k.db"
audit.db.init_db(); audit.keep_file("/a/Uncut 12.mkv", "you asked"); audit.http_pool.arr_req = lambda a, m, p, **k: {"path": "/a/Uncut 12.mkv" if p.endswith("/5") else "/a/other.mkv"}
check("the keep list", [audit._is_kept("sonarr", 5), audit._is_kept("sonarr", 6)], [True, False])
config.DB_PATH = _ko
_ost, hunter._season_titles = hunter._season_titles, lambda ser: {"kinnikuman scramble for the throne": 2}
hunter.http_pool.arr_req = lambda *a, **k: {}
_rv = lambda sn: hunter._release_is_series({"title": "[Z] Kinnikuman - Scramble for the Throne - Episodes 21-25", "seriesId": 7, "episode": {"seasonNumber": sn}}, {7: {"id": 7, "title": "Kinnikuman", "_anidb": []}})
_lv, hunter.llm_agent.verify_suspicious_queue_grab = hunter.llm_agent.verify_suspicious_queue_grab, lambda *a, **k: ("blatant", "another show")
check("the season's own title is this show", [_rv(2), _rv(1)], ["same", "other"])
hunter._season_titles, hunter.llm_agent.verify_suspicious_queue_grab = _ost, _lv
check("direct route: failures per episode", ("_sent_and_failed(f\"sonarr:ep:{eid}\")" in _in.getsource(hunter.direct_fill), "miss=not sent" in _in.getsource(hunter.direct_fill), "a b" in hunter._Names(hunter._Names() | hunter._Names(["A.B"]))), (True, True, True))
check("AI upscales stay out", [hunter._alive({"title": t, "protocol": "usenet"}) for t in ("[EG]Mobile.Suit.Gundam.SEED.50.BD[HEVC.DualAudio.AI-Upscale]", "Show 01 (Upscaled 1080p)", "[hchcsen] Mobile Suit Gundam SEED HD Remaster S01", "AI no Idenshi - 01")], [False, False, True, True])
_gs, _pa = audit.db.get_setting, audit.http_pool.arr_req
audit.db.get_setting = lambda k, d=None: "[74890]" if k == "protected_shows" else _gs(k, d)
audit.http_pool.arr_req = lambda a, m, p, **k: {"tvdbId": 74890 if p.endswith("/1") else 5} if "/series/" in p else {"path": "/a/x.mkv", "seriesId": 1 if p.endswith("/10") else 2}
def _gd(i):
    try: audit.guard_delete("sonarr", i); return "ok"
    except RuntimeError: return "refused"
check("a protected show's file is never deleted", [_gd(10), _gd(20), audit.users_own_file("sonarr", 10), audit.protected_show("74890"), audit.protected_show(None)], ["refused", "ok", True, True, False])
audit.db.get_setting, audit.http_pool.arr_req = _gs, _pa
import ast as _ast, glob as _gl
_bad = []
for _f in _gl.glob("matcher/*.py"):
    _ln = open(_f).read().split("\n")
    for _i, _l in enumerate(_ln):
        if '"DELETE"' in _l and ("episodefile/" in _l or "moviefile/" in _l) and not any("guard_delete(" in x for x in _ln[max(0, _i - 12):_i]) and "rawswap" not in _f:
            _bad.append(f"{_f}:{_i + 1}")
check("every automatic delete passes the last check", [b for b in _bad if "audit.py" not in b], [])
_kx = [{"path": f"/d/[Saiko]Kinnikuman Scramble for The Throne {n:02d}[x265].mkv", "size": 3e8, "episodes": [], "rejections": []} for n in (5, 6)]
_ost, hunter._season_titles = hunter._season_titles, lambda ser: {"kinnikuman scramble for the throne": 2}
hunter._number_own_title(_kx, {205: {"seasonNumber": 2, "episodeNumber": 5}}, {"id": 1}); hunter._season_titles = _ost
check("a pack file nobody asked for is left out, not a blocker", bool(hunter._RE_PER_FILE.search(_kx[1]["rejections"][0]["reason"])), True)
check("language words in titles", [hunter._foreign_only(t) for t in ("Haven't.You.Heard.I'm.Sakamoto.S01E07.Really.Is.Sakamoto.a.Pervert.Sera's.French.Revolution.1080p.BluRay", "Show.S01.FRENCH.1080p.WEB", "Goldorak.S01E70.MULTi.1080p.WEBRip", "KonoSuba.S01E01.1080p.BluRay.Opus2.0.MULTi-DemiHuman", "Show S01E02 German DL 1080p", "Show VOSTFR 01")], [False, True, True, False, True, True])
check("a post named after its first part", [hunter._not_a_video(t) for t in ("[HorribleSubs] Bakuon!! - 06 [1080p] [01+19] - [HorribleSubs] Bakuon!! - 06 [1080p].mkv.001", '[D] Dr.Stone [1/9] - "00 - Eve.ass"')], [False, True])
check("subtitles you can read", [_sc.readable(x) for x in ({"language": "eng"}, {}, {"language": "fre"}, {"language": "por", "title": "English (fansub)"}, {"language": "jpn"})], [True, True, False, True, False])
import tempfile as _tf
from matcher import adopt as _ad
_d = _tf.mkdtemp()
for _n in ("a.mkv", "S02E01.mkv", "S02E01.en.srt"):
    open(f"{_d}/{_n}", "w").close()
_ad.http_pool.arr_req = lambda *a, **k: [{"path": f"{_d}/a.mkv"}]
check("files Sonarr doesn't know", [_ad.stray_files({"id": 1, "path": _d, "statistics": {"episodeFileCount": 1, "totalEpisodeCount": t}}) for t in (3, 1)], [{"S02E01.mkv"}, set()])
import glob, re as _re2
_used = {k for f in glob.glob("matcher/*.py") for k in _re2.findall(r"set_setting\(\s*[\"']([a-z_0-9]+)[\"']", open(f).read())}
check("every setting the code writes is known", sorted(_used - set(config.ALLOWED_SETTINGS) - set(config.INTERNAL_SETTINGS)), [])
print(f"{n} cases, failures: {fail}")
sys.exit(bool(fail))
