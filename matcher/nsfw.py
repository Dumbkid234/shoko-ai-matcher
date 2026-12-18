"""18+ tag suggestions: which shows to hide from some Jellyfin users.

You tag shows with a Shoko user tag ('18+'); Shokofin passes it to Jellyfin, where parental controls block it. This
suggests that tag for shows you haven't decided yet, and only you apply it.

Where the line is (your quiz answers, December 2026): a show gets the tag when titillation is what it is selling -
fan service is the main draw and the premise or the camera revolves around it (Strike Witches, Dragonar Academy,
Walkure Romanze, Kandagawa Jet Girls, Akiba's Trip), or nearly the whole show is sexual jokes (Even the Student Council
Has Its Holes), or it is an explicit adult work. A franchise you tagged in part is tagged whole (To Love-Ru), and a show
whose specials are sexual is tagged (Prisma Illya). Sexual content that serves a comedy, a romance, an action story or
a dark drama does not count, however much of it there is.

AniDB's tag weights (ecchi, nudity, sex) only pick the candidates: Mahoromatic and Walkure Romanze weigh the same and
you split them. The verdict is the model's, with your decisions as its examples; every approve or reject you click
becomes a new example.
"""
import concurrent.futures
import json
import re
import time

from . import config, db, http_pool

TAG_NAME = "18+"
LLM_BUDGET_S = 900        # model time per scheduled run (the job queue is shared); the rest waits for the next run
LLM_BUDGET_MANUAL_S = 3600  # when you click Find Suggestions
LLM_MAX_PER_RUN = 200

PROFILE = (
    "The owner tags a show 18+ ONLY when sexual titillation is what the show is selling: fan service is the main draw "
    "and the premise or camera framing revolves around it, or nearly the whole show is sexual jokes, or it is an explicit "
    "adult work. Do NOT tag when the sexual content serves something else: a comedy, a romance/romcom, an action or "
    "adventure story, a dark drama or horror, or a few infamous scenes in an otherwise different show. Mature content "
    "alone (violence, a sex scene in a drama, nudity in horror) is not the line. Judge what the show is mainly about.")

SEED = [  # (series name, 'tag'|'no', why) from the owner's quiz answers
    ("Strike Witches", "tag", "the trouserless camera framing is the selling point"),
    ("Dragonar Academy", "tag", "nudity and groping gags are most of each episode"),
    ("Walkure Romanze", "tag", "academy harem whose episodes are mostly ecchi situations"),
    ("Kandagawa Jet Girls", "tag", "built around a fan-service game; the camera is the point"),
    ("Akiba's Trip the Animation", "tag", "stripping clothes off is the core premise"),
    ("Even the Student Council Has Its Holes", "tag", "nearly every joke is a sexual joke"),
    ("To Loveru", "tag", "same franchise as To Love-Ru Darkness, which the owner tagged"),
    ("Kill la Kill", "no", "action show; fan service is a running gag"),
    ("Food Wars! Shokugeki no Soma", "no", "cooking show; the foodgasms are comedy"),
    ("Domestic Girlfriend", "no", "romance drama; sex serves the story"),
    ("Nisemonogatari", "no", "a few infamous scenes in a dialogue-driven mystery"),
    ("Elfen Lied", "no", "horror drama; nudity is shock, not titillation"),
    ("Grand Blue Dreaming", "no", "comedy; nudity is for laughs"),
    ("Cyberpunk: Edgerunners", "no", "crime drama with a few sex scenes"),
    ("Lupin the Third: The Woman Called Fujiko Mine", "no", "noir heist series; nudity is part of the storytelling"),
    ("Ebichu Minds the House", "no", "crude comedy"),
    ("Eromanga Sensei", "no", "romcom with suggestive teasing"),
    ("Panty & Stocking with Garterbelt", "no", "a comedy"),
    ("New Panty and Stocking", "no", "a comedy"),
    ("Konosuba: God's Blessing on This Wonderful World!", "no", "isekai comedy"),
    ("Love Hina", "no", "mostly a romance"),
    ("Mushoku Tensei: Jobless Reincarnation", "no", "isekai drama, not about fan service"),
    ("Mushoku Tensei: Jobless Reincarnation (2021)", "no", "isekai drama, not about fan service"),
    ("Chivalry of a Failed Knight", "no", "tournament fights and a romance"),
    ("Mahoromatic: Automatic Maiden", "no", "slice of life and drama"),
    ("My Dress-Up Darling", "no", "cosplay romcom"),
    ("The Quintessential Quintuplets", "no", "romcom"),
    ("Goblin Slayer", "no", "dark fantasy; the assault is not fan service"),
    ("The Familiar of Zero", "no", "fantasy romcom, even its later seasons"),
    ("Sankarea", "no", "dark romance"),
    ("Love Flops", "no", "romcom that turns into sci-fi drama"),
    ("2.5 Dimensional Seduction", "no", "about cosplay, like Dress-Up Darling"),
    ("The 100 Girlfriends Who Really, Really, Really, Really, Really Love You", "no", "gag comedy"),
    ("Gleipnir", "no", "dark action thriller"),
    ("Mysterious Girlfriend X", "no", "a romance"),
    ("Don't Toy with Me, Miss Nagatoro", "no", "teasing romcom"),
    ("Dan Da Dan", "no", "action and romance"),
    ("Ben-To", "no", "action comedy"),
    ("The \"Hentai\" Prince and the Stony Cat.", "no", "whimsical romcom"),
    ("Battle Programmer Shirase", "no", "hacker comedy"),
    ("Is It Wrong to Try to Pick Up Girls in a Dungeon? V", "no", "mainly action"),
    ("Saekano: How to Raise a Boring Girlfriend", "no", "romcom"),
]

_last = {"ran_at": None, "summary": None}


def _key(name):
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def _ensure():
    with db.db_conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS nsfw_decisions (name_key TEXT PRIMARY KEY, name TEXT, verdict TEXT, reason TEXT, "
                  "source TEXT, decided_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS nsfw_suggest (series_id INTEGER PRIMARY KEY, name TEXT, aid INTEGER, verdict TEXT, "
                  "confidence INTEGER, why TEXT, signals TEXT, status TEXT DEFAULT 'pending', updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS nsfw_seen (series_id INTEGER PRIMARY KEY, seen_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        if not c.execute("SELECT 1 FROM nsfw_decisions LIMIT 1").fetchone():
            c.executemany("INSERT OR IGNORE INTO nsfw_decisions (name_key, name, verdict, reason, source) VALUES (?,?,?,?, 'quiz')",
                          [(_key(n), n, v, r) for n, v, r in SEED])


def has_new_shows():
    """A show was added to Shoko since the last look (cheap: one page count). -> bool"""
    try:
        _ensure()
        total = int((http_pool.shoko_req("GET", "/api/v3/Series?pageSize=1&page=1", timeout=30) or {}).get("Total") or 0)
        with db.db_conn() as c:
            seen = c.execute("SELECT count(*) FROM nsfw_seen").fetchone()[0]
        return seen == 0 or total > seen
    except Exception:
        return False


def last_result():
    return dict(_last)


def _tag_id(create=False):
    d = http_pool.shoko_req("GET", "/api/v3/Tag/User", timeout=30) or {}
    for t in (d.get("List") if isinstance(d, dict) else d) or []:
        if _key(t.get("Name")) == _key(TAG_NAME):
            return int(t["ID"])
    if create:
        t = http_pool.shoko_req("POST", "/api/v3/Tag/User", payload={"Name": TAG_NAME, "Description": "NSFW"}, timeout=30) or {}
        return int(t.get("ID") or 0) or None
    return None


def _library():
    """Every Shoko series with its group and AniDB tags. -> [dict]"""
    ser, page = [], 1
    while True:
        d = http_pool.shoko_req("GET", f"/api/v3/Series?pageSize=100&page={page}", timeout=120) or {}
        rows = d.get("List") or []
        ser += [{"sid": int(s["IDs"]["ID"]), "name": s.get("Name") or "", "aid": (s.get("IDs") or {}).get("AniDB"),
                 "group": (s.get("IDs") or {}).get("TopLevelGroup") or (s.get("IDs") or {}).get("ParentGroup")} for s in rows]
        if len(rows) < 100:
            break
        page += 1

    def tags(s):
        try:
            t = http_pool.shoko_req("GET", f"/api/v3/Series/{s['sid']}/Tags?filter=0&excludeDescriptions=true", timeout=60) or []
        except Exception:
            t = []
        s["tags"] = [(x.get("Name") or "", x.get("Weight"), x.get("Source") or "") for x in t]
        return s
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        return list(ex.map(tags, ser))


def _w(s, *names):
    return max([x[1] or 0 for x in s["tags"] if x[0].lower() in names] or [-1])


def _signals(s):
    return {"ecchi": _w(s, "ecchi"), "nudity": _w(s, "nudity"), "sex": _w(s, "sex", "sexual content"),
            "adult": any(x[0].lower() in ("18 restricted", "pornography", "hentai") and (x[1] or 0) > 0 for x in s["tags"])}


def _candidate(sig):
    e, n, sx = sig["ecchi"], sig["nudity"], sig["sex"]
    return sig["adult"] or (e >= 400 and n >= 200) or e >= 500 or sx >= 400 or n >= 500


def _has_tag(s):
    return any(_key(x[0]) == _key(TAG_NAME) for x in s["tags"])


def _mal_link(aid):
    try:
        from . import animedb
        m = (animedb.by_id(anidb_id=aid) or {}).get("mal_id")
        return f"https://myanimelist.net/anime/{int(m)}" if m else ""
    except Exception:
        return ""


def _ask(s, sig, examples):
    from . import groups
    try:
        desc = (http_pool.shoko_req("GET", f"/api/v3/Series/{s['sid']}", timeout=30) or {}).get("Description") or ""
    except Exception:
        desc = ""
    desc = re.sub(r"\[[^\]]*\]|https?://\S+", " ", desc)
    desc = re.sub(r"\s+", " ", desc).strip()[:900]
    top = sorted([x for x in s["tags"] if (x[1] or 0) >= 200 and x[2] != "User"], key=lambda x: -(x[1] or 0))[:30]
    show = {"title": s["name"], "description": desc, "anidb_tags_by_weight_0_600": {x[0]: x[1] for x in top}}
    prompt = (PROFILE + "\n\nTHE OWNER'S DECISIONS (follow this line closely):\n"
              + "\n".join(f"- {n}: {'TAG' if v == 'tag' else 'NO'} ({r})" for n, v, r in examples)
              + f"\n\nSHOW: {json.dumps(show, ensure_ascii=False)}\n"
              'Respond ONLY with JSON: {"verdict": "tag"|"no", "confidence": 0-100, '
              '"reason": "1 short sentence: what the show is mainly about and why that is or is not the line"}')
    j = groups._chat(prompt, predict=160) or {}
    v = "tag" if str(j.get("verdict") or "").lower() == "tag" else "no"
    return v, max(0, min(100, int(j.get("confidence") or 0))), str(j.get("reason") or "")[:240]


def scan(manual=False):
    """Find 18+ suggestions for shows you haven't decided. Nothing is tagged. -> (ok, message)"""
    budget = LLM_BUDGET_MANUAL_S if manual else LLM_BUDGET_S
    _ensure()
    lib = _library()
    with db.db_conn() as c:
        decided = {r["name_key"]: (r["verdict"], r["reason"] or "") for r in c.execute("SELECT * FROM nsfw_decisions")}
        known = {r["series_id"]: r["status"] for r in c.execute("SELECT series_id, status FROM nsfw_suggest")}
        seen = {r[0] for r in c.execute("SELECT series_id FROM nsfw_seen")}
        if not seen:
            # you have been through the library already: from now on only shows added after this are looked at
            c.executemany("INSERT OR IGNORE INTO nsfw_seen (series_id) VALUES (?)", [(s["sid"],) for s in lib])
            seen = {s["sid"] for s in lib}
    new_ids = {s["sid"] for s in lib} - seen
    tagged = [s for s in lib if _has_tag(s)]
    tagged_groups = {}
    for s in tagged:
        tagged_groups.setdefault(s["group"], []).append(s["name"])
    with db.db_conn() as c:
        examples = [(r["name"], r["verdict"], r["reason"] or "") for r in c.execute("SELECT * FROM nsfw_decisions ORDER BY decided_at DESC LIMIT 60")]
    examples += [(s["name"], "tag", "the owner tagged it") for s in tagged[:25]]
    franchise, ask = 0, []
    for s in lib:
        if s["sid"] not in new_ids or _has_tag(s) or s["sid"] in known or _key(s["name"]) in decided:
            continue
        sig = _signals(s)
        if s["group"] in tagged_groups:
            franchise += 1
            _store(s, sig, "tag", 92, "rest of a franchise you tagged (" + ", ".join(tagged_groups[s["group"]][:2]) + ")")
        elif _candidate(sig):
            ask.append((s, sig))
    t0, judged, said_tag = time.time(), 0, 0
    for s, sig in sorted(ask, key=lambda x: -(max(0, x[1]["ecchi"]) + max(0, x[1]["nudity"]) + max(0, x[1]["sex"])))[:LLM_MAX_PER_RUN]:
        if time.time() - t0 > budget:
            break
        config.set_state(progress=f"18+ suggestions: judging {s['name'][:60]}")
        try:
            v, conf, why = _ask(s, sig, examples)
        except Exception as ex:
            print(f"[WARN] 18+ judge {s['name']}: {ex}")
            continue
        judged += 1
        said_tag += v == "tag"
        _store(s, sig, v, conf, why)
    left = max(0, len(ask) - judged)
    done_ids = {s["sid"] for s, _ in ask[:judged]} | (new_ids - {s["sid"] for s, _ in ask})
    with db.db_conn() as c:
        c.executemany("INSERT OR IGNORE INTO nsfw_seen (series_id) VALUES (?)", [(i,) for i in done_ids])
    msg = (f"18+ suggestions ({len(new_ids)} new show(s)): {franchise} from franchises you tagged, {said_tag} of {judged} judged shows to tag"
           + (f", {left} left for the next run" if left else "") + ". Nothing is tagged until you approve.")
    _last.update(ran_at=time.strftime("%Y-%m-%d %H:%M"), summary=msg)
    db.set_setting("nsfw_last", str(int(time.time())))
    config.diag_log("NSFW", msg)
    return True, msg


def _store(s, sig, verdict, conf, why):
    with db.db_conn() as c:
        c.execute("INSERT INTO nsfw_suggest (series_id, name, aid, verdict, confidence, why, signals, status) VALUES (?,?,?,?,?,?,?, 'pending') "
                  "ON CONFLICT(series_id) DO UPDATE SET verdict=excluded.verdict, confidence=excluded.confidence, why=excluded.why, "
                  "signals=excluded.signals, updated_at=CURRENT_TIMESTAMP",
                  (s["sid"], s["name"], s.get("aid"), verdict, conf, why, json.dumps(sig)))


def rows(limit=2000):
    """Suggestions to tag first, then what you decided recently. 'no' verdicts stay out of the list."""
    _ensure()
    with db.db_conn() as c:
        out = [dict(r) for r in c.execute(
            "SELECT * FROM nsfw_suggest WHERE verdict='tag' OR status IN ('applied','rejected') "
            "ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, confidence DESC, name LIMIT ?", (limit,))]
    for r in out:
        r["mal"] = _mal_link(r.get("aid"))
        try:
            r["signals"] = json.loads(r.get("signals") or "{}")
        except Exception:
            r["signals"] = {}
    return out


def _decide(name, verdict, reason):
    with db.db_conn() as c:
        c.execute("INSERT INTO nsfw_decisions (name_key, name, verdict, reason, source) VALUES (?,?,?,?, 'you') "
                  "ON CONFLICT(name_key) DO UPDATE SET verdict=excluded.verdict, reason=excluded.reason, source='you', decided_at=CURRENT_TIMESTAMP",
                  (_key(name), name, verdict, reason))


def apply(series_id):
    """Add the 18+ tag in Shoko (Shokofin passes it to Jellyfin) and remember the decision. -> (ok, message)"""
    _ensure()
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM nsfw_suggest WHERE series_id=?", (int(series_id),)).fetchone()
    tid = _tag_id(create=True)
    if not tid:
        return False, "Couldn't find or create the 18+ tag in Shoko"
    http_pool.shoko_req("POST", f"/api/v3/Series/{int(series_id)}/Tags/User", payload={"IDs": [tid]}, timeout=30)
    with db.db_conn() as c:
        c.execute("UPDATE nsfw_suggest SET status='applied', updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (int(series_id),))
    name = r["name"] if r else str(series_id)
    _decide(name, "tag", (r["why"] if r else "") or "you tagged it")
    return True, f"Tagged {name} 18+ in Shoko (Jellyfin picks it up on its next Shokofin refresh)."


def reject(series_id, why="not what the show is selling"):
    """Not 18+: remembered as an example, so similar shows are judged the same way. -> (ok, message)"""
    _ensure()
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM nsfw_suggest WHERE series_id=?", (int(series_id),)).fetchone()
        c.execute("UPDATE nsfw_suggest SET status='rejected', updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (int(series_id),))
    name = r["name"] if r else str(series_id)
    _decide(name, "no", why)
    return True, f"{name}: left untagged, and remembered as an example."


def undo(series_id):
    """Take the tag off again (or reopen a rejected suggestion). -> (ok, message)"""
    _ensure()
    with db.db_conn() as c:
        r = c.execute("SELECT * FROM nsfw_suggest WHERE series_id=?", (int(series_id),)).fetchone()
    if r and r["status"] == "applied":
        tid = _tag_id()
        if tid:
            http_pool.shoko_req("DELETE", f"/api/v3/Series/{int(series_id)}/Tags/User", payload={"IDs": [tid]}, timeout=30)
    with db.db_conn() as c:
        c.execute("UPDATE nsfw_suggest SET status='pending', updated_at=CURRENT_TIMESTAMP WHERE series_id=?", (int(series_id),))
        if r:
            c.execute("DELETE FROM nsfw_decisions WHERE name_key=? AND source='you'", (_key(r["name"]),))
    return True, f"{r['name'] if r else series_id}: back to a suggestion."


def apply_franchise():
    """Approve every pending suggestion that is only the rest of a franchise you already tagged. -> (ok, message)"""
    _ensure()
    with db.db_conn() as c:
        ids = [r["series_id"] for r in c.execute("SELECT series_id FROM nsfw_suggest WHERE status='pending' AND verdict='tag' "
                                                 "AND why LIKE 'rest of a franchise you tagged%'")]
    for i in ids:
        apply(i)
    return True, f"Tagged {len(ids)} show(s) from franchises you had already tagged."
