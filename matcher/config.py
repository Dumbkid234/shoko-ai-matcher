import os
import socket
import threading
import time

def _env_bool(name, default="false"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


# Optional: force IPv4-only DNS resolution (for hosts/networks without working IPv6)
FORCE_IPV4 = _env_bool("FORCE_IPV4", "false")
if FORCE_IPV4:
    _orig_getaddrinfo = socket.getaddrinfo
    def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
    socket.getaddrinfo = _ipv4_getaddrinfo

VERSION = "11.5.11"
# Bumped only when file-matching logic changes: pending proposals are then decided again once (not on every release)
MATCH_LOGIC_VERSION = VERSION   # every new version judges what still waits once more
SHOKO_URL = os.environ["SHOKO_URL"].rstrip("/")
SHOKO_KEY = os.environ["SHOKO_API_KEY"]
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:8b")
# Every LLM call uses the same context size: Ollama reloads the model whenever num_ctx changes
LLM_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "8192"))


def _physical_cores_allowed():
    """Physical cores this container may run on (CPU pinning / cpuset), counting hyperthread siblings once.
    Ollama sizes its thread pool from the host's cores and ignores pinning; on a pinned container that
    oversubscribes the allowed CPUs and slows CPU-side inference by an order of magnitude."""
    try:
        cpus = sorted(os.sched_getaffinity(0))
    except Exception:
        return 0
    cores = set()
    for c in cpus:
        try:
            with open(f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list") as fh:
                cores.add(fh.read().strip())
        except Exception:
            cores.add(str(c))
    return len(cores)


_bundled = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").startswith(("http://127.0.0.1", "http://localhost"))
LLM_NUM_THREAD = int(os.environ.get("OLLAMA_NUM_THREAD") or ((_physical_cores_allowed() or 0) if _bundled else 0))
# Bigger model for the slow, reasoning-heavy jobs (Shoko Groups AI); file matching stays on OLLAMA_MODEL.
REASON_MODEL = os.environ.get("OLLAMA_REASON_MODEL", "qwen3:30b").strip()
# Optional OpenAI-compatible server (llama.cpp's llama-server) used for every chat call instead of Ollama, e.g. a MoE
# model split across GPU and CPU (Qwen3.6-35B-A3B in ~3.3 GB VRAM). Ollama stays the automatic fallback when it's down.
LLM_OPENAI_URL = os.environ.get("LLM_OPENAI_URL", "").rstrip("/")
LLM_OPENAI_MODEL = os.environ.get("LLM_OPENAI_MODEL", "llama.cpp").strip()
REASON_RAM_MARGIN_GB = float(os.environ.get("REASON_RAM_MARGIN_GB", "3"))
# Sonarr / Radarr (SONARR_* / RADARR_*; legacy ANIME_SONARR_* / ANIME_RADARR_* still accepted)
ANIME_SONARR_URL = (os.environ.get("SONARR_URL") or os.environ.get("ANIME_SONARR_URL") or "").rstrip("/")
ANIME_SONARR_KEY = os.environ.get("SONARR_API_KEY") or os.environ.get("ANIME_SONARR_API_KEY") or ""
ANIME_RADARR_URL = (os.environ.get("RADARR_URL") or os.environ.get("ANIME_RADARR_URL") or "").rstrip("/")
ANIME_RADARR_KEY = os.environ.get("RADARR_API_KEY") or os.environ.get("ANIME_RADARR_API_KEY") or ""
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_KEY = os.environ.get("JELLYFIN_API_KEY", "")
SEARXNG_URL = os.environ.get("SEARXNG_URL", "").rstrip("/")
# Engines asked first (DuckDuckGo CAPTCHAs and Google CSE rate limits leave SearXNG's defaults empty); "" = SearXNG's defaults
SEARXNG_ENGINES = os.environ.get("SEARXNG_ENGINES", "bing,yahoo").strip()
# Optional: TMDB API key (v3 key or v4 read token, free at themoviedb.org) for TMDB episode groups (DVD/absolute/story-arc orders)
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
# Release Hunter: searches Prowlarr for monitored episodes/movies Sonarr/Radarr couldn't find and pushes them back
PROWLARR_URL = os.environ.get("PROWLARR_URL", "").rstrip("/")
PROWLARR_KEY = os.environ.get("PROWLARR_API_KEY", "")
HUNT_DRY_RUN = os.environ.get("HUNT_DRY_RUN", "").lower() in ("1", "true", "yes")
# Private trackers with a minimum seeding time: a download from one is never deleted from the download client by
# the app (only taken out of Sonarr/Radarr's queue), so it keeps seeding. Indexer names, '|'-separated, case-insensitive.
SEED_PROTECT_TRACKERS = os.environ.get("SEED_PROTECT_TRACKERS", "torrentleech|bakabt")


def seed_protected(indexer):
    """True when a queue item's indexer is one of SEED_PROTECT_TRACKERS ('TorrentLeech (Prowlarr)')."""
    pats = [p.strip().lower() for p in SEED_PROTECT_TRACKERS.split("|") if p.strip()]
    name = str(indexer or "").lower().replace(" ", "")
    return any(p.replace(" ", "") in name for p in pats)
# Container paths of your media library mounts, shown in System Health / Debug Report (comma-separated)
MEDIA_PATHS = [p.strip() for p in os.environ.get("MEDIA_PATHS", "").split(",") if p.strip()]
VRAM_PAUSE_MB = int(os.environ.get("VRAM_PAUSE_THRESHOLD_MB", "1100"))
AUTO_AVDUMP = _env_bool("AUTO_AVDUMP", "true")
PRE_RESCAN_COOLDOWN_HOURS = float(os.environ.get("PRE_RESCAN_COOLDOWN_HOURS", "12"))
SCAN_HOURS = float(os.environ.get("SCAN_INTERVAL_HOURS", "6"))
WEBHOOK_DELAY_SEC = int(os.environ.get("WEBHOOK_DELAY_SEC", "90"))
WEBHOOK_MAX_WAIT_SEC = int(os.environ.get("WEBHOOK_MAX_WAIT_SEC", "900"))
PORT = int(os.environ.get("PORT", "8766"))

DB_PATH = "/data/queue.db"
ANIBRIDGE_PATH = "/data/anibridge_mappings.min.json"
ANIBRIDGE_URL = "https://github.com/anibridge/anibridge-mappings/releases/latest/download/mappings.min.json"
ANIME_IDS_PATH = "/data/anime_ids.json"
ANIME_IDS_URL = "https://raw.githubusercontent.com/Kometa-Team/Anime-IDs/master/anime_ids.json"

TIER1_SOURCES = {"AniBridge+Arr", "Override+Arr", "IDs+Arr", "IDs+Arr ±1d", "Arr Title", "Auto-Import+Arr", "Name+Arr", "Date + length"}
ALLOWED_SETTINGS = {"auto_approve_tier1", "ai_auto_sure", "auto_blocklist_arr", "auto_sort_groups", "group_preferences",
                    "group_rule_spinoffs", "group_rule_remakes", "group_rule_crossovers", "group_rule_universe", "group_learn_pin",
                    "poster_auto", "poster_jf_refresh", "group_big_model", "hunt_auto", "hunt_budget", "hunt_fallback", "specials_auto", "seadex_auto", "guard_auto", "adopt_auto"}
# written by the app itself, never from the UI
INTERNAL_SETTINGS = {"pending_redo_left", "shifted_last", "group_languages", "slots_given_back", "film_profile_restore", "shoko_lost", "protected_shows", "profile_restore", "raw_families", "strays_left", "origin_backfill_v1", "hunt_fill_rules", "hunt_ova_rules", "freeleech_open", "poster_pick", "poster_pick_previewed2", "hunt_last_run", "hunt_last_report", "maint_last", "groups_ai_last", "adopt_last", "pending_logic_version", "manami_updated", "nsfw_last", "orphan_roots", "audit_unlinked"}

scan_lock = threading.Lock()
audit_lock = threading.Lock()
state_lock = threading.Lock()
scan_state = {
    "running": False, "paused_vram": False, "jf_vram_mb": 0, "jf_transcodes": 0,
    "last_run": None, "progress": "Idle", "last_error": None,
    "stage": "", "cur": 0, "total": 0, "sub": "", "op_started": 0.0, "signalr_connected": False,
}

_ttl_cache_lock = threading.Lock()
_ttl_cache = {}
_diag_lock = threading.Lock()
_diag_logs = []


def set_state(**kwargs):
    with state_lock:
        scan_state.update(kwargs)


def get_state_snapshot():
    with state_lock:
        return dict(scan_state)


_ttl_swept = 0.0


def ttl_cached(key, ttl_sec, fn):
    now = time.monotonic()
    with _ttl_cache_lock:
        entry = _ttl_cache.get(key)
        if entry and (now - entry[0]) < ttl_sec:
            return entry[1]
    val = fn()
    with _ttl_cache_lock:
        _ttl_cache[key] = (now, val, now + ttl_sec)
        global _ttl_swept
        if now - _ttl_swept > 600:   # what ran out is dropped: whole episode lists of 1,000 shows used to stay in memory
            _ttl_swept = now
            for k in [k for k, v in _ttl_cache.items() if v[2] < now]:
                del _ttl_cache[k]
    return val


def ttl_invalidate(key):
    with _ttl_cache_lock:
        _ttl_cache.pop(key, None)


def diag_log(level, msg):
    from . import telemetry   # late import: telemetry imports config
    with _diag_lock:
        _diag_logs.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "level": level, "msg": telemetry.redact(msg)[:300]})
        if len(_diag_logs) > 200:
            del _diag_logs[:-200]


def get_diag_logs(limit=40):
    with _diag_lock:
        return list(_diag_logs[-limit:])
