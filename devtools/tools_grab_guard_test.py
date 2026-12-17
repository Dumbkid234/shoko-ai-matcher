"""AI download guard regression: known wrong grabs (sequel, other adaptation, film) must be flagged, real ones not.
Run in the container: PYTHONPATH=/app python3 tools_grab_guard_test.py (needs the GPU free; Jellyfin transcodes pause it)."""
from matcher import db; db.init_db()
from matcher import llm_agent as L, hunter, http_pool
_S = {x["title"]: x for x in http_pool.arr_req("sonarr", "GET", "/api/v3/series")}
def seasons(t):
    return hunter._season_overview(dict(_S[t])) if t in _S else None
cases = [
 ("sonarr", "Getter Robo Arc - S01E03 (1080p VRV Dual Audio WEB-DL -KS-)", "Getter Robo", 1974, "S01E03", [{"season": 1, "episode": 3, "title": "Defeat the Dinosaur Empire!"}], "wrong"),
 ("sonarr", "SAINT SEIYA Knights of the Zodiac S02E04 The Black Saints 1080p CR WEB-DL", "Saint Seiya", 1986, "S02E04", [{"season": 2, "episode": 4, "title": "The Fearful Poseidon"}], "wrong"),
 ("sonarr", "Mazinger Z Infinity 2017 1080p BluRay Dual Audio", "Mazinger Z", 1972, "S01E05", [{"season": 1, "episode": 5, "title": "The Mysterious Robot"}], "wrong"),
 ("sonarr", "[HEVC] Big Windup! - Ookiku Furikabutte [Season 1] [BD 1080p x265 HEVC AAC] [Dual Audio]", "Big Windup!", 2007, "S01E01", [{"season": 1, "episode": 1, "title": "True Ace"}], "ok"),
 ("sonarr", "[Judas] Bungou Stray Dogs Wan! - S02E03 [1080p]", "Bungo Stray Dogs Wan!", 2021, "S02E03", [{"season": 2, "episode": 3, "title": "Episode 3"}], "ok"),
 ("sonarr", "[SubsPlease] Kingdom 4th Season - 14 (1080p)", "Kingdom (2012)", 2012, "S04E14", [{"season": 4, "episode": 14, "title": "The Sound of Hooves"}], "ok"),
 ("sonarr", "Slam.Dunk.S01E18.Two.Minutes.Left.Ill.Take.Sendo.Down.1080p.CR.WEB-DL", "Slam Dunk", 1993, "S01E18", [{"season": 1, "episode": 18, "title": "Two Minutes Left! I'll Take Sendoh Down!"}], "ok"),
 ("sonarr", "[nekotan] Star Blazers 2199 S01 (BD 1080p x265 10-bit Opus)", "Star Blazers 2199", 2012, "S01E01", [{"season": 1, "episode": 1, "title": "The Ocean of the Stars"}], "ok"),
 ("sonarr", "[Erai-raws] Yamato yo Towa ni - Rebel 3199 - 06 [1080p CR WEBRip HEVC EAC3]", "Star Blazers 2199", 2012, "S04E06", [{"season": 4, "episode": 6, "title": "Advance of the Black Fleet"}], "ok"),
 ("sonarr", "[nekotan] Space Battleship Yamato 2205 (BD 1080p x265 10-bit Opus)", "Star Blazers 2199", 2012, "S03E01", [{"season": 3, "episode": 1, "title": "A Galactic War is About to Break Out! Assemble the Yamato Crew"}], "ok"),
 ("sonarr", "Saint Seiya The Lost Canvas - 15 [720p] HorribleSubs", "Saint Seiya", 1986, "S08E02", [{"season": 8, "episode": 2, "title": "The Lost Canvas: Fallen Angel"}], "ok"),
 ("sonarr", "meow meow - Kokoro Connect (2012) - S00E01 - The Days Fall Apart [Bluray-1080p]", "Kokoro Connect", 2012, "S00E01", [{"season": 0, "episode": 1, "title": "The Days Fall Apart"}], "ok"),
]
L._QUEUE_LLM_CACHE.clear()
good = 0
for a, rel, t, y, lbl, eps, want in cases:
    r = L.verify_suspicious_queue_grab(a, rel, t, target_year=y, tlbl=lbl, episodes=eps, seasons=seasons(t))
    got = "wrong" if r[0] else "ok"
    good += got == want
    print("PASS" if got == want else "FAIL", want, "|", rel[:50], "|", (r[1] or "")[:110], flush=True)
print(f"{good}/{len(cases)}")
