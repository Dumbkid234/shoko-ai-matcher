"""Serial background job queue: one worker, de-duplicated by key, visible in the Web UI.

Every long-running action (scans, audits, remaps, AI planning, batched SignalR audits)
goes through submit(). Jobs run one at a time in submission order, so a click while
something else is running is queued instead of silently dropped.
"""
import collections
import threading
import time
import traceback

from . import config, telemetry

_cv = threading.Condition()
_pending = collections.OrderedDict()   # key -> job dict, in run order
_running = None
_history = collections.deque(maxlen=25)
_worker = None
LOCK_WAIT_MAX_S = 3600


def _ensure_worker():
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_loop, name="job-worker", daemon=True)
        _worker.start()


def submit(key, label, fn, *args, **kwargs):
    """Queue fn(*args, **kwargs). Returns (accepted, message). A key already waiting is not queued twice."""
    with _cv:
        if key in _pending:
            pos = list(_pending).index(key) + 1
            if args or kwargs:   # asked for by hand (a forced hunt): the waiting one, which might skip itself, does as asked
                _pending[key].update(fn=fn, args=args, kwargs=kwargs)
            return False, f"Already queued: {_pending[key]['label']} (position {pos})."
        ahead_job = _running or (next(iter(_pending.values())) if _pending else None)
        _pending[key] = {"key": key, "label": label, "fn": fn, "args": args, "kwargs": kwargs, "queued_at": time.time()}
        pos = len(_pending)
        _ensure_worker()
        _cv.notify()
    if ahead_job is None:
        return True, f"Started: {label}."
    return True, f"Queued: {label} (position {pos}, waiting for '{ahead_job['label']}')."


def cancel(key):
    with _cv:
        job = _pending.pop(key, None)
    if job:
        config.diag_log("JOB", f"Cancelled queued job: {job['label']}")
        return True, f"Cancelled: {job['label']}."
    return False, "That job is no longer waiting (it may have started or finished)."


def is_pending_or_running(key):
    with _cv:
        return key in _pending or (_running is not None and _running["key"] == key)


def _interpret(res):
    if res is None:
        return True, "Done"
    if isinstance(res, bool):
        return res, "Done" if res else "Skipped (another job held the lock or nothing to do)"
    if isinstance(res, tuple) and res and isinstance(res[0], bool):
        return res[0], str(res[1]) if len(res) > 1 else ("Done" if res[0] else "Failed")
    return True, str(res)[:300]


def _wait_for_locks(job):
    """Other code paths may still hold scan/audit locks briefly; wait instead of failing."""
    t0 = time.time()
    while (config.scan_lock.locked() or config.audit_lock.locked()) and time.time() - t0 < LOCK_WAIT_MAX_S:
        job["waiting_lock"] = True
        time.sleep(1)
    job["waiting_lock"] = False


def _loop():
    global _running
    while True:
        with _cv:
            while not _pending:
                _cv.wait()
            _, job = _pending.popitem(last=False)
            job["started_at"] = time.time()
            _running = job
        ok, msg = False, ""
        try:
            _wait_for_locks(job)
            ok, msg = _interpret(job["fn"](*job["args"], **job["kwargs"]))
        except Exception as e:
            ok, msg = False, telemetry.redact(f"{type(e).__name__}: {e}")
            telemetry.record_error(f"job:{job['key']}", e)
            print(telemetry.redact(traceback.format_exc()).rstrip())
        dur = round(time.time() - job["started_at"], 1)
        try:
            telemetry.record_job(job["key"], ok, dur, msg)
        except Exception:
            pass
        with _cv:
            _history.appendleft({"key": job["key"], "label": job["label"], "ok": ok, "msg": msg[:300],
                                 "finished_at": time.time(), "duration_s": dur})
            _running = None
        config.diag_log("JOB" if ok else "JOB_FAIL", f"{job['label']} ({dur}s): {msg[:200]}")


def snapshot():
    now = time.time()
    with _cv:
        run = None
        if _running is not None:
            run = {"key": _running["key"], "label": _running["label"],
                   "elapsed_s": round(now - _running.get("started_at", now)),
                   "waiting_lock": bool(_running.get("waiting_lock"))}
        pend = [{"key": j["key"], "label": j["label"], "waiting_s": round(now - j["queued_at"])} for j in _pending.values()]
        hist = [dict(h, ago_s=round(now - h["finished_at"])) for h in list(_history)[:8]]
    return {"running": run, "pending": pend, "recent": hist}
