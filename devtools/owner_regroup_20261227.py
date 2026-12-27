"""Owner-approved regrouping of Dec 27, 2026. Run inside the matcher container (--dry to look). Every move has undo and its reason."""
import json
import sys
import time

sys.path.insert(0, "/app")
from matcher import db, groups, http_pool

DRY = "--dry" in sys.argv
R = http_pool.shoko_req
# (title of the show, series ids, "own" or the series whose group takes them, main series, why)
SHOWS = [
    ("Macross II", [3169], "own", 3169, "Macross II is an alternate sequel with its own cast; it only shares the brand with Do You Remember Love"),
    ("Macross Plus", [3222], "own", 3222, "Macross Plus has its own leads and story; it only shares the brand and timeline with Macross 7"),
    ("Super Dimension Fortress Macross", [3185, 3467], 2751, 3185, "the 1982 series, its film Do You Remember Love and Flash Back 2012 share Hikaru, Minmay and Misa"),
    ("Macross 7", [3334], 2852, 2852, "Macross Dynamite 7 is the sequel OVA of Macross 7 with Basara"),
    ("Macross Delta", [3443, 3248], 1703, 1703, "both Delta films retell and end the Delta series with Walkure; a film goes with the series in its title"),
    ("Macross Frontier", [], 1706, 1706, "the Frontier series with its two films, Labyrinth of Time, its music clips and FB7, all led by its cast"),
    ("Saint Seiya", [3093, 3090, 3073, 3151], 3044, 3044, "the Hades chapters and Heaven Chapter continue the 1986 series with the same bronze saints; Omega is a later generation"),
    ("Saint Seiya Omega", [], 3059, 3059, "a later generation of saints with new leads: its own show"),
    ("Getter Robo (1974)", [3061, 3427, 3188], "own", 3061, "the 1974 series, its sequel Getter Robo G (Starvengers) and the crossover film of 1976 are one TV run"),
    ("Getter Robo Arc", [3053], "own", 3053, "an adaptation of the last manga with new leads, not a sequel to the TV series or Armageddon"),
    ("Getter Robo: Armageddon", [], 3054, 3054, "a 1998 reimagining in a continuity of its own"),
    ("Star Blazers 2199", [1705, 3283, 3124, 3129, 1728], "own", 1705, "the remake of 2012 and its sequels 2202, 2205 and 3199: a remake and its sequels are one show, apart from the 1974 original"),
    ("Star Blazers (1974)", [], 3178, 3178, "the original series, its sequels and films of 1974-1983, and Yamato 2520, which follows them"),
    ("Rebuild of Evangelion", [489, 490, 652, 658], "own", 489, "the four films retell the TV series as a story of their own; End of Evangelion and Death & Rebirth stay with the TV series"),
    ("Neon Genesis Evangelion", [], 23, 23, "the TV series with the films that end it"),
    ("Ghost in the Shell", [2491, 2528], 577, 577, "Innocence is the sequel of the 1995 film and 2.0 its new cut; Stand Alone Complex, Arise and the 2026 series are other continuities"),
    ("Dragon Ball Z", [558, 2050, 2210, 3424], 2133, 2133, "Battle of Gods and Resurrection F are Dragon Ball Z films; the Bardock special and its sequel tell the start of Z"),
    ("Naruto", [3109], 193, 193, "The Last: Naruto the Movie ends Naruto Shippuden with its cast"),
    ("Boruto", [], 2197, 2197, "a new generation of leads: the owner wants it as its own show"),
]
PINNED = [3057, 2868, 287]   # Arise is another continuity: not merged with the films
PREFS = (" One brand can be several shows: an entry goes with the show whose story and cast it continues, not with a later series of the same brand. "
         "A film goes with the series in its title. A remake and its sequels are one show apart from the original.")


def top(sid):
    s = R("GET", f"/api/v3/Series/{int(sid)}", timeout=30)
    return s["Name"], int(s["IDs"]["ParentGroup"])


def gname(gid):
    return R("GET", f"/api/v3/Group/{int(gid)}", timeout=30)["Name"]


groups._ensure_tables()
if not DRY:
    with open("/data/groups_before_20261227.json", "w") as f:
        json.dump([(s["IDs"]["ID"], s["Name"], s["IDs"]["ParentGroup"]) for s in groups.shoko_list_all("/api/v3/Series")], f)
for label, ids, where, main, why in SHOWS:
    todo = [x for x in ids if where == "own" or top(x)[1] != top(where)[1]]
    print(f"{label}: " + ("; ".join(f"{top(x)[0]} (from {gname(top(x)[1])})" for x in todo) or "nothing to move"))
    if DRY:
        continue
    for batch in ([todo] if where == "own" else [[x] for x in todo]):
        if not batch:
            continue
        name, frm = top(batch[0])
        d = {"series_id": batch[0], "series": name, "cluster_ids": batch, "from_group": frm, "from_name": gname(frm)}
        d.update({"own": True} if where == "own" else {"to_group": top(where)[1], "to_name": gname(top(where)[1])})
        key = f"owner:20261227:{batch[0]}"
        with db.db_conn() as c:
            c.execute("INSERT OR REPLACE INTO group_fixes (fix_key, kind, title, reason, detail_json, safe, status, undo_json, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, 0, 'proposed', NULL, CURRENT_TIMESTAMP)", (key, "split" if where == "own" else "join", name, why, json.dumps(d)))
        print("   ", groups.apply_fix(key))
        groups._record_feedback(d, "the owner decided", "", why)
    gid = top(main)[1]
    R("PUT", f"/api/v3/Group/{gid}", payload={"PreferredSeriesID": main}, timeout=30)
    if label == "Rebuild of Evangelion":
        R("PUT", f"/api/v3/Group/{gid}", payload={"Name": label, "HasCustomName": True, "PreferredSeriesID": main}, timeout=30)
    groups.set_note(gid, f"Owner-approved (Dec 27, 2026): {why}.", label)
    for s in R("GET", f"/api/v3/Group/{gid}/Series?recursive=false", timeout=30) or []:
        if label not in ("Saint Seiya",) or s["IDs"]["ID"] in ids:   # its 2019 remake is still open to a suggestion
            groups.set_pin(s["IDs"]["ID"], True, s["Name"])
if not DRY:
    for x in PINNED:
        groups.set_pin(x, True, top(x)[0])
    p = groups.preferences()
    if "One brand can be several shows" not in p:
        db.set_setting("group_preferences", (p + PREFS)[:1400])
    time.sleep(2)
    print("prefs", len(groups.preferences()))
