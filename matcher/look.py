"""Look at a poster before it is used. Sites list posters under the wrong show, season or story arc: 'SKET Dance' had a Hidamari
Sketch poster, 'Show by Rock!!' one of Baby Shark, Naruto the one of its first arc ('Land of Waves'). The llama.cpp model with its
vision file (mmproj*.gguf beside the model) compares each candidate with the entry's official cover."""
import base64
import json
import re
import subprocess
import time

from . import config, db, http_pool

COVER_W, CAND_W = 160, 256      # pixels wide: big enough to read a title, small enough for the processor
MIN_SCORE = 6
RULES = 1                       # raise to have every poster looked at again
_state = {"at": 0.0, "ok": False}
SCHEMA = {"type": "object", "properties": {
    "printed": {"type": "string"},
    "mark": {"type": "string", "enum": ["none", "title", "season or part", "volume or disc", "arc or episode", "date or advert", "other show"]},
    "same_show": {"type": "string", "enum": ["yes", "no", "unsure"]},
    "live_action": {"type": "boolean"},
    "who": {"type": "string", "enum": ["main characters", "side character", "nobody"]},
    "clear": {"type": "boolean"},
    "score": {"type": "integer"}}, "required": ["printed", "mark", "same_show", "live_action", "who", "clear", "score"]}


def available():
    """The model server is up and can see pictures. Asked again every 10 minutes. -> bool"""
    if not config.LLM_OPENAI_URL:
        return False
    if time.time() - _state["at"] > 600:
        try:
            p = json.loads(http_pool.http_bytes("GET", f"{config.LLM_OPENAI_URL}/props", timeout=10))
            _state["ok"] = bool((p.get("modalities") or {}).get("vision"))
        except Exception:
            _state["ok"] = False
        _state["at"] = time.time()
    return _state["ok"]


def _small(data, width):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-vf", f"scale={width}:-2", "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "-"],
                       input=data, capture_output=True, timeout=60)
    if not p.stdout:
        raise RuntimeError("picture could not be read")
    return "data:image/jpeg;base64," + base64.b64encode(p.stdout).decode()


def prompt(name, part):
    return (f"Picture 1 is the official cover of the anime '{name}'. Picture 2 was listed as a poster for it, but such lists are often wrong. "
            f"Should picture 2 be the poster of {'this part of the show' if part else 'the whole anime'}?\n"
            "printed: the words readable on picture 2. mark: what they say (title = only the show's own name).\n"
            "same_show: the same anime, judged by hair, clothes, faces and drawing style, or by its printed title.\n"
            "live_action: photos of real people. who: who is on picture 2. clear: not washed out, not nearly black, no collage of small pictures.\n"
            "score 0-10: how well picture 2 stands for it. 3 or less for another show, one story arc, one disc or volume, an advert with dates, "
            "or only a side character" + ("." if part else ", or one season."))


_PART_WORDS = re.compile(r"\b(?:(?:\w+\s+)?(?:season|saison|staffel|temporada|stagione|stage|part|cour)(?:\s+\w+)?|(?:vol(?:ume)?|disc|dvd|episodes?)\b\.?\s*\d*)\b|\u7b2c.{1,2}\u671f", re.I)


def names_a_part(printed, name):
    """The words read on it name a season, stage or volume that isn't in the entry's own name: 'Initial D Fifth Stage' passed
    for Initial D as 'title'. -> bool"""
    own = " ".join(re.findall(r"\w+", str(name or "").lower()))
    return any(" ".join(re.findall(r"\w+", m.group(0).lower())) not in own for m in _PART_WORDS.finditer(str(printed or "")))


def passes(r, part=False, name=""):
    """The answer as a yes or no. part: the entry is itself a later season, so its season's name on it is right. -> bool"""
    try:
        if not part and names_a_part(r["printed"], name):
            return False
        if r["same_show"] == "no" or r["live_action"] or not r["clear"] or r["who"] == "side character":
            return False
        return int(r["score"]) >= MIN_SCORE and r["mark"] in (("none", "title", "season or part") if part else ("none", "title"))
    except (KeyError, TypeError, ValueError):
        return False


def plainly_wrong(r):
    """Not even worth suggesting: another show, real people or an advert. Who is on it and how well it stands for the show are
    a matter of taste, and yours: the model gave 2 of 10 to good covers of Haganai, Nisekoi and Noragami. -> bool"""
    return r.get("same_show") == "no" or bool(r.get("live_action")) or r.get("mark") in ("other show", "date or advert")


def remembered(key, aid):
    """The answer about a poster looked at before, or None"""
    try:
        with db.db_conn() as c:
            r = c.execute("SELECT answer FROM poster_looks WHERE k=?", (f"{RULES}:{aid}:{key}",)).fetchone()
        return json.loads(r["answer"]) if r else None
    except Exception:
        return None


def judge(key, cover_url, cand_url, name, aid, part=False):
    """-> the model's answer (remembered per poster and entry), or None when it can't be asked"""
    from . import posters
    k = f"{RULES}:{aid}:{key}"
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS poster_looks (k TEXT PRIMARY KEY, answer TEXT, seconds INTEGER, at INTEGER)")
        r = c.execute("SELECT answer FROM poster_looks WHERE k=?", (k,)).fetchone()
    if r:
        return json.loads(r["answer"])
    if not available():
        return None
    t = time.time()
    try:
        pics = [{"type": "image_url", "image_url": {"url": _small(posters._fetch(u), w)}} for u, w in ((cover_url, COVER_W), (cand_url, CAND_W))]
        body = {"messages": [{"role": "user", "content": pics + [{"type": "text", "text": prompt(name, part)}]}], "temperature": 0.1, "max_tokens": 200,
                "chat_template_kwargs": {"enable_thinking": False}, "response_format": {"type": "json_schema", "json_schema": {"name": "r", "schema": SCHEMA}}}
        raw = http_pool.http_bytes("POST", f"{config.LLM_OPENAI_URL}/v1/chat/completions", headers={"Content-Type": "application/json"},
                                   body=json.dumps(body).encode(), timeout=900)
        out = json.loads(json.loads(raw)["choices"][0]["message"]["content"])
    except Exception as ex:
        print(f"[WARN] Posters: '{name}' could not be looked at: {str(ex)[:120]}")
        return None
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO poster_looks VALUES (?,?,?,?)", (k, json.dumps(out), round(time.time() - t), int(time.time())))
    return out
