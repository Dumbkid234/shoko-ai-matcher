"""Weekly housekeeping so the app keeps itself in shape without anyone looking after it."""
import os
import time

from . import config, db

EVERY_DAYS = 7
SIG_KEEP_DAYS = 90        # poster fingerprints (~15 KB each) not refreshed in this long are dropped; re-made on demand


def run(force=False):
    now = int(time.time())
    last = int(db.get_setting("maint_last", "0") or 0)
    if not force and now - last < EVERY_DAYS * 86400:
        return True, f"Maintenance ran {int((now - last) / 86400)} day(s) ago"
    db.set_setting("maint_last", str(now))
    notes = []
    size0 = os.path.getsize(config.DB_PATH) if os.path.exists(config.DB_PATH) else 0
    with db.db_conn() as c:
        try:
            n = c.execute("DELETE FROM poster_sig WHERE at < ?", (now - SIG_KEEP_DAYS * 86400,)).rowcount
            notes.append(f"{n} old poster fingerprint(s) dropped")
        except Exception:
            pass
        for table, col, days in (("hunt_log", "last_hunt", 180), ("seadex_log", "checked_at", 365), ("tmdb_link_log", "checked_at", 365)):
            try:
                n = c.execute(f"DELETE FROM {table} WHERE {col} < ?", (now - days * 86400,)).rowcount
                if n:
                    notes.append(f"{n} {table} row(s) older than {days} days dropped")
            except Exception:
                pass
    try:
        from . import posters
        n = posters.pack_old_sigs()
        if n:
            notes.append(f"{n} poster fingerprint(s) compressed")
    except Exception as ex:
        notes.append(f"fingerprints not compressed ({str(ex)[:80]})")
    try:
        from . import animedb
        n = animedb.refresh_manami()
        if n:
            notes.append(f"anime-offline-database refreshed ({n} entries)")
    except Exception as ex:
        notes.append(f"anime-offline-database refresh failed: {ex}")
    try:
        from . import adopt
        n = adopt.remove_emptied()
        if n:
            notes.append(f"{n} emptied folder(s) of adopted packs removed")
    except Exception as ex:
        notes.append(f"empty folders skipped ({str(ex)[:80]})")
    # empty staging folders left after Radarr imported adopted films
    for root in ("/Anime Movies/_adopt",):
        try:
            for d in os.listdir(root):
                p = os.path.join(root, d)
                if os.path.isdir(p) and not os.listdir(p):
                    os.rmdir(p)
        except Exception:
            pass
    try:
        with db.db_conn() as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with db.db_conn() as c:
            c.isolation_level = None
            c.execute("VACUUM")
    except Exception as ex:
        notes.append(f"compacting skipped ({str(ex)[:80]})")
    size1 = os.path.getsize(config.DB_PATH) if os.path.exists(config.DB_PATH) else 0
    msg = f"Maintenance: database {size0 / 1e6:.0f} MB -> {size1 / 1e6:.0f} MB" + ("; " + "; ".join(notes) if notes else "")
    config.diag_log("MAINT", msg)
    return True, msg
