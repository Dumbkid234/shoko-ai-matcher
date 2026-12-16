"""Backfill test on a COPY of the matcher database (not shipped; run inside the container with PYTHONPATH at the new code)."""
import shutil
from matcher import config
shutil.copy("/data/queue.db", "/tmp/origin_test.db")
config.DB_PATH = "/tmp/origin_test.db"
from matcher import db, origin, clients
db.init_db()
print("backfill:", origin.backfill_remaps())
with db.db_conn() as c:
    for r in c.execute("SELECT ep_file_id, file_name, source_title, download_id, via FROM arr_file_origin ORDER BY ep_file_id"):
        print(f"  ef#{r['ep_file_id']} {str(r['file_name'])[:55]} <- {str(r['source_title'])[:60]} dl={str(r['download_id'])[:8]}")
# the release-name source the checks will now see for the Lost Universe file
cache = clients.ScanCache()
