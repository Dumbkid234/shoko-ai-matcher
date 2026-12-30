import gzip
import http.client
import json
import socket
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


def _may_resend(method, err, reused):
    """Whether a failed request may be sent a second time. A timeout never is: the server may still be working on it, so
    a second POST would start a second search, import or AI answer (and a GET would only double the wait). A closed
    connection is retried when nothing can have been processed: a refused connection, a kept-alive socket the server had
    already dropped, or a plain read."""
    if isinstance(err, TimeoutError):
        return False
    return method.upper() in ("GET", "HEAD") or reused or isinstance(err, (ConnectionRefusedError, socket.gaierror))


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
            reused = conn.sock is not None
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
                    nu = urllib.parse.urlsplit(cur_url)
                    if headers and (nu.hostname, nu.port or (443 if nu.scheme == "https" else 80)) != (host, port):
                        # an API key is for the server it was given to, never for one that server redirects to
                        headers = {k: v for k, v in headers.items() if k.lower() not in ("x-api-key", "apikey", "authorization", "cookie")}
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
                if attempt == 0 and _may_resend(method, e, reused):
                    telemetry.bump("http_stale_reconnects")   # harmless: retried on a fresh socket
                    continue
                telemetry.record_http(host, port, method, path, (time.monotonic() - t0) * 1000.0, error=type(e).__name__)
                raise
        if last_err is not None:
            raise last_err
    raise RuntimeError(telemetry.redact(f"Too many redirects on {url}"))


_openai_down = {"until": 0.0}
_llm_turn = threading.Lock()     # the server answers one question at a time: asked two at once, the second one timed out


def _llm_alive():
    try:
        http_bytes("GET", f"{config.LLM_OPENAI_URL}/health", timeout=10)
        return True
    except Exception:
        return False


def _fits(payload):
    """Does the question fit the fallback model? Ollama cuts what doesn't and answers the rest: a 9,800-token question was
    judged by its last 4,000. -> bool"""
    size = len(json.dumps(payload.get("messages") or [], ensure_ascii=False)) + len(json.dumps(payload.get("tools") or [], ensure_ascii=False))
    o = payload.get("options") or {}
    return size / 3.5 + int(o.get("num_predict") or 300) <= int(o.get("num_ctx") or 4096)


def _openai_chat(payload, timeout):
    """An Ollama /api/chat payload sent to an OpenAI-compatible server (llama.cpp), answered in Ollama's shape:
    tool calls, JSON formats and thinking on/off are translated both ways."""
    o = payload.get("options") or {}
    think = bool(payload.get("think"))
    msgs, pend = [], []
    for i, m in enumerate(payload.get("messages") or []):
        role = m.get("role") or "assistant"
        if role == "assistant" and m.get("tool_calls"):
            tcs = []
            for j, tc in enumerate(m["tool_calls"]):
                f = tc.get("function") or {}
                a = f.get("arguments")
                tid = tc.get("id") or f"call_{i}_{j}"
                pend.append(tid)
                tcs.append({"id": tid, "type": "function", "function": {"name": f.get("name"), "arguments": a if isinstance(a, str) else json.dumps(a or {})}})
            msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": tcs})
        elif role == "tool":
            msgs.append({"role": "tool", "content": m.get("content") or "", "tool_call_id": pend.pop(0) if pend else "call_x"})
        elif (m.get("content") or "").strip():
            msgs.append({"role": role, "content": m.get("content")})
    body = {"messages": msgs, "temperature": o.get("temperature", 0.1),
            "max_tokens": max(int(o.get("num_predict") or 600), 4096 if think else 600),
            "chat_template_kwargs": {"enable_thinking": think}}
    if payload.get("tools"):
        body["tools"] = payload["tools"]
    fmt = payload.get("format")
    if isinstance(fmt, dict):
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "r", "schema": fmt}}
    elif fmt == "json":
        body["response_format"] = {"type": "json_object"}
    raw = http_bytes("POST", f"{config.LLM_OPENAI_URL}/v1/chat/completions", headers={"Content-Type": "application/json", "Accept": "application/json"},
                     body=json.dumps(body).encode("utf-8"), timeout=max(timeout, 300))
    r = json.loads(raw.decode("utf-8", errors="replace"))
    rm = (r.get("choices") or [{}])[0].get("message") or {}
    msg = {"role": "assistant", "content": rm.get("content") or ""}
    if rm.get("reasoning_content"):
        msg["thinking"] = rm["reasoning_content"]
    if rm.get("tool_calls"):
        calls = []
        for tc in rm["tool_calls"]:
            f = tc.get("function") or {}
            try:
                args = json.loads(f.get("arguments") or "{}")
            except Exception:
                args = {}
            calls.append({"id": tc.get("id"), "function": {"name": f.get("name"), "arguments": args}})
        msg["tool_calls"] = calls
    u = r.get("usage") or {}
    return {"model": config.LLM_OPENAI_MODEL, "message": msg, "done": True,
            "prompt_eval_count": u.get("prompt_tokens"), "eval_count": u.get("completion_tokens")}


def http_json(method, url, headers=None, payload=None, timeout=60):
    if (config.LLM_OPENAI_URL and isinstance(payload, dict) and payload.get("messages") is not None
            and url.rstrip("/").endswith("/api/chat") and url.startswith(config.OLLAMA_URL) and time.time() >= _openai_down["until"]):
        t0 = time.monotonic()
        try:
            with _llm_turn:
                try:
                    out = _openai_chat(payload, timeout)
                except Exception as e:
                    # busy, not gone (a film is being transcoded, another program asks too): once more before a smaller model decides
                    if str(e).startswith("HTTP 4") or "timed out" not in str(e).lower() or not _llm_alive():
                        raise
                    print("[WARN] The AI was too slow to answer; asking once more")
                    out = _openai_chat(payload, max(timeout, 600))
            telemetry.record_llm(out, (time.monotonic() - t0) * 1000.0, model=config.LLM_OPENAI_MODEL)
            return out
        except Exception as e:
            if str(e).startswith("HTTP 4"):
                raise   # a bad request is ours to fix, not a reason to switch models
            # Server down or restarting: Ollama answers meanwhile. The bundled server (localhost) only needs ~35 s to
            # load after a container start, so it is tried again after a minute; an outside server after 5 minutes
            local = "://127.0.0.1" in config.LLM_OPENAI_URL or "://localhost" in config.LLM_OPENAI_URL
            wait_s = 60 if local else 300
            _openai_down["until"] = time.time() + wait_s
            print(f"[WARN] {config.LLM_OPENAI_URL} unavailable ({str(e)[:120]}); using Ollama for {wait_s} s")
    if (config.LLM_OPENAI_URL and isinstance(payload, dict) and payload.get("messages") is not None and url.startswith(config.OLLAMA_URL)
            and url.rstrip("/").endswith("/api/chat") and not _fits(payload)):
        raise RuntimeError("the AI server is down and the question is too long for the small model: asked again later")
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
