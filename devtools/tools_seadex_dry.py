"""SeaDex upgrader dry run on a COPY of the matcher database (not shipped). Nothing is pushed. argv: check searches"""
import json, shutil, sys
from matcher import config
shutil.copy("/data/queue.db", "/tmp/sdx_test.db")
config.DB_PATH = "/tmp/sdx_test.db"
from matcher import db, seadex_upgrade
db.init_db()
rep = seadex_upgrade.run(dry=True, check=int(sys.argv[1]), searches=int(sys.argv[2]))
print({k: v for k, v in rep.items() if k != "items"})
for it in rep["items"]:
    print("-", it["status"], "|", it["name"][:34], "|", (it.get("why") or "")[:150], "|", (it.get("release") or "")[:80], it.get("gb") or "", it.get("mapping") or "")
