"""SeaDex upgrader LIVE small run on the real database (not shipped). argv: check searches"""
import sys
from matcher import seadex_upgrade
rep = seadex_upgrade.run(dry=False, check=int(sys.argv[1]), searches=int(sys.argv[2]))
print({k: v for k, v in rep.items() if k != "items"})
for it in rep["items"]:
    print("-", it["status"], "|", it["name"][:34], "|", (it.get("why") or "")[:140], "|", (it.get("release") or "")[:80], it.get("gb") or "", it.get("rejected") or "")
