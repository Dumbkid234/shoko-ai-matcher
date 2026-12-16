"""Release Hunter dry run on a COPY of the matcher database (not shipped). Nothing is pushed. argv[1] = search budget."""
import json, shutil, sys
from matcher import config
shutil.copy("/data/queue.db", "/tmp/hunt_test.db")
config.DB_PATH = "/tmp/hunt_test.db"
config.HUNT_DRY_RUN = True
from matcher import db, hunter
db.init_db()
db.set_setting("hunt_budget", sys.argv[1] if len(sys.argv) > 1 else "8")
print(hunter.run(force=True))
rep = json.loads(db.get_setting("hunt_last_report", "{}"))
print("searched:", rep.get("searched"))
print("errors:", rep.get("errors"))
print("SENT (dry):"); [print("  ", x[:200]) for x in rep.get("sent", [])]
print("missed:", len(rep.get("missed", [])))
from collections import Counter
print(Counter(x.split(": ", 1)[1].split(" (")[0][:60] for x in rep.get("missed", [])).most_common(6))
for x in rep.get("missed", [])[:12]: print("  -", x[:170])
