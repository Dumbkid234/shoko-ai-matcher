import contextlib
import sqlite3

from . import config


@contextlib.contextmanager
def db_conn():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db_conn() as c:
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("""
        CREATE TABLE IF NOT EXISTS proposals (
            file_id INTEGER PRIMARY KEY, rel_path TEXT NOT NULL, filename TEXT NOT NULL,
            series_id INTEGER, series_name TEXT, episode_id INTEGER, episode_ids_json TEXT,
            anidb_id INTEGER, range_start TEXT, range_end TEXT, episode_label TEXT,
            confidence INTEGER DEFAULT 0, source TEXT DEFAULT 'AI', meta_flag TEXT DEFAULT '',
            reason TEXT, status TEXT DEFAULT 'pending', avdumped_at TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        for col in (
            "source TEXT DEFAULT 'AI'", "avdumped_at TEXT", "episode_ids_json TEXT",
            "anidb_id INTEGER", "range_start TEXT", "range_end TEXT", "meta_flag TEXT DEFAULT ''",
        ):
            try:
                c.execute(f"ALTER TABLE proposals ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        c.execute("CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status)")
        c.execute("CREATE TABLE IF NOT EXISTS avdump_log (file_id INTEGER PRIMARY KEY, dumped_at INTEGER NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS manual_rescan_log (file_id INTEGER PRIMARY KEY, checked_at INTEGER NOT NULL, first_seen_at INTEGER)")
        try:
            c.execute("ALTER TABLE manual_rescan_log ADD COLUMN first_seen_at INTEGER")
        except sqlite3.OperationalError:
            pass
        c.execute("CREATE TABLE IF NOT EXISTS pre_rescan_log (file_id INTEGER PRIMARY KEY, rescanned_at INTEGER NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS traces (file_id INTEGER PRIMARY KEY, trace_json TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        c.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        c.execute("INSERT OR IGNORE INTO settings (k, v) VALUES ('auto_approve_tier1', 'true')")
        c.execute("INSERT OR IGNORE INTO settings (k, v) VALUES ('auto_blocklist_arr', 'false')")
        c.execute("""
        CREATE TABLE IF NOT EXISTS arr_audits (
            audit_key TEXT PRIMARY KEY, stage TEXT NOT NULL, arr_type TEXT NOT NULL,
            severity TEXT DEFAULT 'warn', title TEXT NOT NULL,
            target_label TEXT DEFAULT '', actual_label TEXT DEFAULT '', reason TEXT NOT NULL,
            queue_id INTEGER, download_id TEXT DEFAULT '', arr_file_id INTEGER, shoko_file_id INTEGER,
            status TEXT DEFAULT 'open', updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_arr_audits_status ON arr_audits(status)")
        try:   # what a delete was meant to lead to: search | unmonitor | delete_only | search_restored
            c.execute("ALTER TABLE arr_audits ADD COLUMN fix_action TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        c.execute("""
        CREATE TABLE IF NOT EXISTS ai_tasks (
            task_key TEXT PRIMARY KEY, arr_type TEXT NOT NULL, title TEXT NOT NULL,
            action TEXT NOT NULL, confidence INTEGER DEFAULT 0, summary TEXT DEFAULT '',
            payload_json TEXT DEFAULT '{}', status TEXT DEFAULT 'proposed',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_type TEXT NOT NULL,
            title TEXT DEFAULT '',
            tvdb_id INTEGER,
            tmdb_id INTEGER,
            season INTEGER,
            anidb_id INTEGER,
            ep_offset INTEGER DEFAULT 0,
            note TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS scan_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT DEFAULT CURRENT_TIMESTAMP,
            mode TEXT, total_files INTEGER, det_count INTEGER, ai_count INTEGER,
            auto_linked INTEGER, elapsed_s REAL, cache_hits INTEGER, cache_misses INTEGER, stats_json TEXT
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS remap_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            series_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            path TEXT NOT NULL,
            file_count INTEGER DEFAULT 0,
            moves_json TEXT NOT NULL,
            status TEXT DEFAULT 'applied',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS arr_file_origin (
            arr_type TEXT NOT NULL,
            series_id INTEGER NOT NULL,
            ep_file_id INTEGER NOT NULL,
            file_name TEXT,
            source_title TEXT,
            download_id TEXT,
            dropped_path TEXT,
            scene_name TEXT,
            original_file_path TEXT,
            release_group TEXT,
            via TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (arr_type, ep_file_id)
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS llm_lessons (
            id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT, example TEXT, verdict TEXT, why TEXT,
            source TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(domain, example)
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS feedback_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER, action TEXT,
            rel_path TEXT, prev_series TEXT, prev_episode TEXT, prev_conf INTEGER, prev_source TEXT,
            new_series TEXT, new_episode TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)


def get_setting(k, default=""):
    with db_conn() as c:
        r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default


def set_setting(k, v):
    if k not in config.ALLOWED_SETTINGS and k not in config.INTERNAL_SETTINGS:
        raise ValueError(f"Unsupported setting: {k}")
    with db_conn() as c:
        c.execute("INSERT OR REPLACE INTO settings (k, v) VALUES (?, ?)", (k, str(v)))


def list_overrides():
    with db_conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM overrides ORDER BY id DESC").fetchall()]


def add_override(rule_type, title="", tvdb_id=None, tmdb_id=None, season=None, anidb_id=None, ep_offset=0, note=""):
    if rule_type not in ("ignore_audit", "map_series"):
        raise ValueError("rule_type must be ignore_audit or map_series")
    with db_conn() as c:
        c.execute(
            "INSERT INTO overrides (rule_type, title, tvdb_id, tmdb_id, season, anidb_id, ep_offset, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rule_type, (title or "").strip(), tvdb_id, tmdb_id, season, anidb_id, int(ep_offset or 0), (note or "").strip()[:240]),
        )


def delete_override(oid):
    with db_conn() as c:
        c.execute("DELETE FROM overrides WHERE id=?", (int(oid),))


def list_remap_history(limit=10):
    with db_conn() as c:
        return [dict(r) for r in c.execute("SELECT id, series_id, title, path, file_count, status, created_at FROM remap_history WHERE status='applied' ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()]
