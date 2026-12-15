import gzip
import http.client
import json
import ssl
import threading
import time
import urllib.parse

from . import config, telemetry

_tls = threading.local()
_SSL_CTX = ssl.create_default_context()


def _get_pool():
    p = getattr(_tls, "pool", None)
    if p is None:
        p = {}
        _tls.pool = p
    return p


# Servers drop idle keep-alive sockets (Kestrel/uvicorn/Cloudflare: 5-120 s). Reusing one after a long
# idle gap costs a failed request + retry (v8.3 report: RemoteDisconnected on 5 services), so reconnect.
_IDLE_REUSE_S = 20.0


def _get_conn(scheme, host, port, timeout):
    pool = _get_pool()
    key = (scheme, host, port)
    conn = pool.get(key)
    if conn is not None and (time.monotonic() - getattr(conn, "_last_used", 0.0)) > _IDLE_REUSE_S:
        try:
            conn.close()
        except Exception:
            pass
        pool.pop(key, None)
        conn = None
    if conn is not None:
        conn.timeout = timeout
        if conn.sock is not None:
            try:
                conn.sock.settimeout(timeout)
            except OSError:
                pass
        return conn
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CTX)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    pool[key] = conn
    return conn


def _drop_conn(scheme, host, port):
    pool = _get_pool()
    c = pool.pop((scheme, host, port), None)
    if c is not None:
        try:
            c.close()
        except Exception:
            pass


def http_bytes(method, url, headers=None, body=None, timeout=60, max_redirects=5):
    cur_url = url
    for _ in range(max_redirects + 1):
        u = urllib.parse.urlsplit(cur_url)
        scheme = u.scheme.lower()
        host = u.hostname
        port = u.port or (443 if scheme == "https" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query

        hdrs = {
            "Accept": "*/*",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
            "User-Agent": f"shoko-ai-matcher/{config.VERSION}",
        }
        if headers:
            hdrs.update(headers)
        if body is not None:
            hdrs["Content-Length"] = str(len(body))
        elif method.upper() in ("POST", "PUT", "PATCH"):
            hdrs.setdefault("Content-Length", "0")

        last_err = None
        for attempt in range(2):
            conn = _get_conn(scheme, host, port, timeout)
            t0 = time.monotonic()
            try:
                conn.request(method.upper(), path, body=body, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                conn._last_used = time.monotonic()
                status = resp.status
                telemetry.record_http(host, port, method, path, (time.monotonic() - t0) * 1000.0, status=status,
                                      error=(f"http_{status}" if status >= 400 else None))
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                if resp_hdrs.get("connection", "").lower() == "close":
                    _drop_conn(scheme, host, port)
                if resp_hdrs.get("content-encoding", "").lower() == "gzip" and raw:
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:
                        pass
                if status in (301, 302, 303, 307, 308) and resp_hdrs.get("location"):
                    cur_url = urllib.parse.urljoin(cur_url, resp_hdrs["location"])
                    if status == 303:
                        method, body = "GET", None
                    last_err = None
                    break
                if status >= 400:
                    err_txt = raw.decode("utf-8", errors="replace")[:300]
                    raise RuntimeError(telemetry.redact(f"HTTP {status} on {cur_url}: {err_txt}"))
                return raw
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, http.client.CannotSendRequest,
                    http.client.ResponseNotReady, BrokenPipeError, ConnectionResetError, OSError) as e:
                _drop_conn(scheme, host, port)
                last_err = e
                if attempt == 0:
                    telemetry.bump("http_stale_reconnects")   # harmless: retried on a fresh socket
                    continue
                telemetry.record_http(host, port, method, path, (time.monotonic() - t0) * 1000.0, error=type(e).__name__)
                raise
        if last_err is not None:
            raise last_err
    raise RuntimeError(telemetry.redact(f"Too many redirects on {url}"))


def http_json(method, url, headers=None, payload=None, timeout=60):
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    is_llm = isinstance(payload, dict) and ("messages" in payload or "prompt" in payload) and url.rstrip("/").endswith(("/api/chat", "/api/generate"))
    if is_llm and config.LLM_NUM_THREAD > 0 and url.startswith(config.OLLAMA_URL):
        opts = dict(payload.get("options") or {})
        opts.setdefault("num_thread", config.LLM_NUM_THREAD)   # match the CPU pinning (see config)
        payload = dict(payload, options=opts)
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    t0 = time.monotonic()
    try:
        raw = http_bytes(method, url, headers=hdrs, body=body, timeout=timeout)
        txt = raw.decode("utf-8", errors="replace").strip()
        out = json.loads(txt) if txt else {}
    except Exception as e:
        if is_llm:
            telemetry.record_llm(None, (time.monotonic() - t0) * 1000.0, model=payload.get("model"), error=type(e).__name__)
        raise
    if is_llm:
        telemetry.record_llm(out, (time.monotonic() - t0) * 1000.0, model=payload.get("model"))
    return out


def shoko_req(method, path, payload=None, timeout=30):
    return http_json(method, f"{config.SHOKO_URL}{path}", headers={"apikey": config.SHOKO_KEY}, payload=payload, timeout=timeout)


def arr_req(arr_type, method, path, payload=None, timeout=20):
    if arr_type == "sonarr":
        if not config.ANIME_SONARR_URL or not config.ANIME_SONARR_KEY:
            raise RuntimeError("SONARR_URL / SONARR_API_KEY not configured")
        return http_json(method, f"{config.ANIME_SONARR_URL}{path}", headers={"X-Api-Key": config.ANIME_SONARR_KEY}, payload=payload, timeout=timeout)
    if arr_type == "radarr":
        if not config.ANIME_RADARR_URL or not config.ANIME_RADARR_KEY:
            raise RuntimeError("RADARR_URL / RADARR_API_KEY not configured")
        return http_json(method, f"{config.ANIME_RADARR_URL}{path}", headers={"X-Api-Key": config.ANIME_RADARR_KEY}, payload=payload, timeout=timeout)
    raise ValueError(f"Unknown arr_type: {arr_type}")
