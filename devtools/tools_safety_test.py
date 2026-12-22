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
print(f"{n} cases, failures: {fail}")
sys.exit(bool(fail))
