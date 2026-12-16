"""Adopt hand-added folders (not shipped). argv: --live --delete-dupes --profile=<sonarr profile id> <folder-substring> ..."""
import sys, os, json
from matcher import adopt
live, dele = "--live" in sys.argv, "--delete-dupes" in sys.argv
prof = next((int(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--profile=")), None)
pats = [a for a in sys.argv[1:] if not a.startswith("--")]
folders = sorted((d for d in os.listdir("/anime") if any(p.lower() in d.lower() for p in pats)
                  and "[tvdb-" not in d and "[imdbid-" not in d), key=lambda d: ("remaster" in d.lower(), d))
tot = {"episodes": 0, "movies": 0, "dupes": 0, "deleted": 0, "left": 0}
added = set()
for fo in folders:
    r = adopt.adopt_folder(fo, dry=not live, delete_dupes=dele, sonarr_profile=prof)
    for k in ("episodes", "movies"): tot[k] += r[k]
    for k in ("dupes", "deleted", "left"): tot[k] += len(r[k])
    added |= set(r["added"])
    print(f"{fo[:70]:70s} ep {r['episodes']:3d} film {r['movies']:2d} dup {len(r['dupes'])} left {len(r['left'])}")
    for n, why in r["left"][:3]: print("     left:", n[-60:], "-", why)
    for d in r["dupes"][:3]: print("     dupe:", d)
print("TOTAL", tot, "| new arr entries:", sorted(added)[:40])
