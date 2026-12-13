"""Runtime telemetry for the Debug Report: per-service HTTP stats, LLM call stats, job stats,
grouped warnings, recent errors with short tracebacks, and event counters.

Everything here is in-memory (reset on container restart), bounded in size, and passed
through redact() so API keys and tokens never reach the report or the Docker log.
"""
import collections
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse

from . import config

STARTED_AT = time.time()
_lock = threading.Lock()

_http = {}          # service -> stats
_endpoints = {}     # (service, method, path_template) -> stats
_llm = {}           # caller -> stats
_jobs = {}          # job type -> stats
_warnings = collections.OrderedDict()   # template -> {count, first, last, example}
_errors = collections.deque(maxlen=30)
_counters = collections.Counter()
_vram = {"pauses": 0, "paused_s": 0.0}

_SECRET_PARAM = re.compile(r"((?:api_?key|apikey|access_token|token|password|secret)=)[^&\s\"']+", re.I)
_DIGITS = re.compile(r"\d+")
_WARN_PREFIXES = ("[WARN", "[ERROR", "[AGENT-ERROR")


# ------------------------------------------------------------------ redaction
def _secret_values():
    vals = [config.SHOKO_KEY, config.ANIME_SONARR_KEY, config.ANIME_RADARR_KEY, config.JELLYFIN_KEY]
    return [v for v in vals if v and len(v) >= 6]


def redact(text):
    s = str(text)
    s = _SECRET_PARAM.sub(r"\1***", s)
    for v in _secret_values():
        if v in s:
            s = s.replace(v, "***")
    return s


# ------------------------------------------------------------------ helpers
def _service_of(host, port):
    hp = f"{host}:{port}".lower()
    for name, url in (("shoko", config.SHOKO_URL), ("sonarr", config.ANIME_SONARR_URL), ("radarr", config.ANIME_RADARR_URL),
                      ("ollama", config.OLLAMA_URL), ("jellyfin", config.JELLYFIN_URL), ("searxng", config.SEARXNG_URL)):
        if not url:
            continue
        u = urllib.parse.urlsplit(url)
        if f"{(u.hostname or '').lower()}:{u.port or (443 if u.scheme == 'https' else 80)}" == hp:
            return name
    h = (host or "").lower()
    if "anilist" in h:
        return "anilist"
    if "releases.moe" in h or "seadex" in h:
        return "seadex"
    if "github" in h:
        return "github"
    return h or "?"


def _path_template(path):
    p = (path or "/").split("?", 1)[0]
    if "/PathEndsWith/" in p:                       # filename lookups: group them, don't list each title
        p = p.split("/PathEndsWith/", 1)[0] + "/PathEndsWith/{name}"
    return _DIGITS.sub("{n}", p)[:80]


def _pct(samples, q):
    if not samples:
        return 0
    s = sorted(samples)
    return round(s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))])


def _caller():
    """Name of the first matcher function above the HTTP layer (labels LLM calls by purpose)."""
    f = sys._getframe(2)
    while f is not None:
        mod = f.f_globals.get("__name__", "")
        if mod.startswith("matcher.") and not mod.endswith(("http_pool", "telemetry")):
            return f"{mod.split('.')[-1]}.{f.f_code.co_name}"
        f = f.f_back
    return "?"


# ------------------------------------------------------------------ recorders
def record_http(host, port, method, path, ms, status=None, error=None):
    svc = _service_of(host, port)
    tmpl = _path_template(path)
    with _lock:
        s = _http.setdefault(svc, {"requests": 0, "errors": 0, "total_ms": 0.0, "max_ms": 0.0,
                                   "status": collections.Counter(), "error_kinds": collections.Counter(),
                                   "samples": collections.deque(maxlen=300)})
        s["requests"] += 1
        s["total_ms"] += ms
        s["max_ms"] = max(s["max_ms"], ms)
        s["samples"].append(ms)
        if status is not None:
            s["status"][str(status)] += 1
        if error:
            s["errors"] += 1
            s["error_kinds"][error] += 1
        e = _endpoints.setdefault((svc, method.upper(), tmpl), {"requests": 0, "errors": 0, "total_ms": 0.0, "max_ms": 0.0})
        e["requests"] += 1
        e["total_ms"] += ms
        e["max_ms"] = max(e["max_ms"], ms)
        if error:
            e["errors"] += 1
        if len(_endpoints) > 400:   # keep memory bounded
            for k in sorted(_endpoints, key=lambda k: _endpoints[k]["total_ms"])[:100]:
                _endpoints.pop(k, None)


def record_llm(resp, ms, model=None, error=None):
    who = _caller()
    with _lock:
        s = _llm.setdefault(who, {"calls": 0, "errors": 0, "total_s": 0.0, "max_s": 0.0, "prompt_tokens": 0,
                                  "eval_tokens": 0, "eval_s": 0.0, "cold_loads": 0, "load_s": 0.0,
                                  "done_reasons": collections.Counter(), "model": model})
        s["calls"] += 1
        s["total_s"] += ms / 1000.0
        s["max_s"] = max(s["max_s"], ms / 1000.0)
        if error:
            s["errors"] += 1
            s["done_reasons"]["error:" + error] += 1
            return
        r = resp if isinstance(resp, dict) else {}
        s["prompt_tokens"] += int(r.get("prompt_eval_count") or 0)
        s["eval_tokens"] += int(r.get("eval_count") or 0)
        s["eval_s"] += (r.get("eval_duration") or 0) / 1e9
        load_s = (r.get("load_duration") or 0) / 1e9
        s["load_s"] += load_s
        if load_s > 1.0:
            s["cold_loads"] += 1
        if r.get("done_reason"):
            s["done_reasons"][str(r["done_reason"])] += 1


def record_job(key, ok, duration_s, msg=""):
    jtype = str(key).split(":", 1)[0]
    with _lock:
        s = _jobs.setdefault(jtype, {"runs": 0, "ok": 0, "failed": 0, "total_s": 0.0, "max_s": 0.0, "last_fail": None})
        s["runs"] += 1
        s["ok" if ok else "failed"] += 1
        s["total_s"] += duration_s
        s["max_s"] = max(s["max_s"], duration_s)
        if not ok:
            s["last_fail"] = redact(msg)[:200]


def record_error(where, exc):
    tb = traceback.extract_tb(exc.__traceback__)[-6:] if exc.__traceback__ else []
    with _lock:
        _errors.appendleft({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "where": where,
                            "error": redact(f"{type(exc).__name__}: {exc}")[:300],
                            "trace": [f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name}" for fr in tb]})


def record_vram_pause(seconds):
    with _lock:
        _vram["pauses"] += 1
        _vram["paused_s"] += seconds


def bump(name, n=1):
    with _lock:
        _counters[name] += n


def _record_warning(line):
    tmpl = _DIGITS.sub("#", line)[:160]
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        w = _warnings.get(tmpl)
        if w is None:
            if len(_warnings) >= 60:
                _warnings.popitem(last=False)
            w = _warnings[tmpl] = {"count": 0, "first": now}
        w["count"] += 1
        w["last"] = now
        w["example"] = line[:300]
        _warnings.move_to_end(tmpl)


# ------------------------------------------------------------------ stdout tee
class _Tee:
    """Wraps stdout: redacts secrets from Docker log output and collects [WARN]/[ERROR] lines."""
    def __init__(self, inner):
        self._inner = inner
        self._buf = ""
        self._blk = threading.Lock()

    def write(self, s):
        s = redact(s)
        lines = []
        with self._blk:
            self._buf += s
            if "\n" in self._buf:
                *lines, self._buf = self._buf.split("\n")
        for ln in lines:
            if ln.lstrip().startswith(_WARN_PREFIXES):
                _record_warning(ln.strip())
        return self._inner.write(s)

    def flush(self):
        return self._inner.flush()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def install():
    """Redact (and collect warnings from) everything the app writes to the Docker log."""
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout)
    if not isinstance(sys.stderr, _Tee):
        sys.stderr = _Tee(sys.stderr)


# ------------------------------------------------------------------ snapshot
def snapshot():
    with _lock:
        http = {}
        for svc, s in _http.items():
            n = s["requests"]
            http[svc] = {"requests": n, "errors": s["errors"], "error_rate_pct": round(100.0 * s["errors"] / n, 1) if n else 0,
                         "avg_ms": round(s["total_ms"] / n) if n else 0, "p50_ms": _pct(s["samples"], 0.5),
                         "p95_ms": _pct(s["samples"], 0.95), "max_ms": round(s["max_ms"]),
                         "total_s": round(s["total_ms"] / 1000.0, 1),
                         "status_codes": dict(s["status"]), "error_kinds": dict(s["error_kinds"])}
        endpoints = [{"service": k[0], "method": k[1], "path": k[2], "requests": v["requests"], "errors": v["errors"],
                      "avg_ms": round(v["total_ms"] / v["requests"]) if v["requests"] else 0,
                      "max_ms": round(v["max_ms"]), "total_s": round(v["total_ms"] / 1000.0, 1)}
                     for k, v in _endpoints.items()]
        endpoints.sort(key=lambda e: e["total_s"], reverse=True)
        llm = {}
        for who, s in _llm.items():
            ok_calls = s["calls"] - s["errors"]
            llm[who] = {"model": s["model"], "calls": s["calls"], "errors": s["errors"],
                        "avg_s": round(s["total_s"] / s["calls"], 2) if s["calls"] else 0, "max_s": round(s["max_s"], 1),
                        "total_s": round(s["total_s"], 1),
                        "avg_prompt_tokens": round(s["prompt_tokens"] / ok_calls) if ok_calls else 0,
                        "avg_eval_tokens": round(s["eval_tokens"] / ok_calls) if ok_calls else 0,
                        "tokens_per_s": round(s["eval_tokens"] / s["eval_s"], 1) if s["eval_s"] else 0,
                        "cold_loads": s["cold_loads"], "load_s_total": round(s["load_s"], 1),
                        "done_reasons": dict(s["done_reasons"])}
        jobs = {k: {"runs": v["runs"], "ok": v["ok"], "failed": v["failed"],
                    "avg_s": round(v["total_s"] / v["runs"], 1) if v["runs"] else 0, "max_s": round(v["max_s"], 1),
                    "last_fail": v["last_fail"]} for k, v in _jobs.items()}
        warnings = sorted(({"template": t, **w} for t, w in _warnings.items()), key=lambda w: w["count"], reverse=True)
        return {
            "uptime_h": round((time.time() - STARTED_AT) / 3600.0, 2),
            "http_by_service": http,
            "slowest_endpoints": endpoints[:25],
            "llm_by_caller": llm,
            "vram_yield": {"pauses": _vram["pauses"], "paused_min": round(_vram["paused_s"] / 60.0, 1)},
            "jobs_by_type": jobs,
            "counters": dict(_counters),
            "warnings_grouped": warnings[:40],
            "recent_errors": list(_errors),
        }
