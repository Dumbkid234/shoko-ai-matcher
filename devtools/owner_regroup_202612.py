"""Owner-requested regrouping (Dec 2026). Run inside the matcher container. Each change is a group_fixes row applied
through groups.apply_fix, so it has undo and is recorded as the owner's decision for the AI."""
import json
import sys
from matcher import db, groups, http_pool

DRY = "--dry" in sys.argv
NOTE = ("Owner-approved grouping (Dec 2026): Gundam is split like Dragon Ball: one show per titled series with its own "
        "compilation films/OVAs; side stories with new leads are their own shows; big standalone films stand alone.")

GUNDAM = [
    ("Mobile Suit Gundam", [1136, 2639, 2637, 2641, 2554, 2642, 2638]),
    ("Mobile Suit Zeta Gundam", [1134, 2553, 2572, 2557]),
    ("Mobile Suit Gundam ZZ", [2595]),
    ("Char's Counterattack", [1224]),
    ("Gundam 0080: War in the Pocket", [2562]),
    ("Gundam 0083: Stardust Memory", [2536, 2587]),
    ("Gundam: The 08th MS Team", [1135, 1137]),
    ("Gundam MS IGLOO", [2551, 2564, 2548]),
    ("Gundam Thunderbolt", [2643, 2866]),
    ("Gundam F91", [2552]),
    ("Victory Gundam", [2576]),
    ("Gundam Unicorn", [2765, 2729]),
    ("Gundam Narrative", [2540]),
    ("Gundam: Hathaway", [2563]),
    ("Gundam: Twilight Axis", [2546]),
    ("Turn A Gundam", [2537, 2555, 2541]),
    ("Gundam Reconguista in G", [2534, 2565, 2538]),
    ("Gundam shorts & anniversary specials", [2574, 2544, 2559, 2543, 2594]),
    ("Gundam Wing", [1132, 2556, 2568, 2567]),
    ("Gundam SEED", [2478, 2596, 2592, 2593]),
    ("Gundam SEED Destiny", [2586, 2589, 2590, 2591, 2566, 2588]),
    ("Gundam SEED C.E.73: Stargazer", [2545]),
    ("Gundam SEED MSV Astray", [2542]),
    ("Gundam 00", [2532, 2583, 2560, 2585, 2561, 2584]),
    ("Iron-Blooded Orphans", [2699, 2708]),
    ("The Witch from Mercury", [182, 530]),
    ("G Gundam", [2550]),
    ("Gundam X", [2575]),
    ("Gundam AGE", [2547, 2549]),
    ("Gundam GQuuuuuuX", [2291]),
    ("Gundam Build Fighters", [2579, 2581, 2573]),
    ("Gundam Build Fighters Try", [2580, 2582]),
    ("Gundam Build Divers Re:Rise", [2571, 2570]),
    ("Gundam Breaker: Battlogue", [2558]),
    ("SD Gundam Sangokuden", [2533, 2535]),
    ("SD Gundam World: Sangoku Soketsuden", [2597]),
    ("SD Gundam World Heroes", [2601]),
    ("Mobile Suit Gundam-san", [2569]),
]
MOVES = [  # (series_id, into the group of series_id, why)
    (2970, 191, "Owner: Little Witch Academia is one show (the films and the 2017 series share Akko and her friends)"),
    (2973, 266, "Owner: the Walking Alone OVA belongs to Bungo Stray Dogs"),
    (2932, 199, "FLCL: Shoegaze is officially FLCL season 5, a sequel to FLCL Alternative"),
]


def series(sid):
    s = http_pool.shoko_req("GET", f"/api/v3/Series/{int(sid)}", timeout=30)
    return s["Name"], int(s["IDs"]["TopLevelGroup"])


def gname(gid):
    return http_pool.shoko_req("GET", f"/api/v3/Group/{int(gid)}", timeout=30)["Name"]


def put(fix_key, kind, title, reason, detail):
    with db.db_conn() as c:
        c.execute("INSERT OR REPLACE INTO group_fixes (fix_key, kind, title, reason, detail_json, safe, status, undo_json, updated_at) "
                  "VALUES (?, ?, ?, ?, ?, 0, 'proposed', NULL, CURRENT_TIMESTAMP)", (fix_key, kind, title, reason, json.dumps(detail)))


groups._ensure_tables()
for sid, near, why in MOVES:
    name, frm = series(sid)
    _, to = series(near)
    if frm == to:
        print("already:", name)
        continue
    d = {"series_id": sid, "series": name, "from_group": frm, "from_name": gname(frm), "to_group": to, "to_name": gname(to)}
    print("move:", name, "->", d["to_name"])
    if not DRY:
        put(f"owner:move:{sid}", "join", name, why, d)
        print("  ", groups.apply_fix(f"owner:move:{sid}"))

for label, ids in GUNDAM:
    name, frm = series(ids[0])
    members = [series(x) for x in ids]
    print(f"show: {label:40s} <- " + "; ".join(n[:40] for n, _ in members))
    if DRY:
        continue
    d = {"series_id": ids[0], "series": name, "cluster_ids": ids, "own": True, "from_group": frm, "from_name": gname(frm)}
    put(f"owner:gundam:{ids[0]}", "split", name, NOTE, d)
    print("  ", groups.apply_fix(f"owner:gundam:{ids[0]}"))
    _, gid = series(ids[0])
    groups.set_note(gid, NOTE + f" This show: {label}.", label)
    groups.set_lock(gid, True, label)
