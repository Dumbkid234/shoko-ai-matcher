"""Pure-stdlib RFC 6455 WebSocket + SignalR JSON protocol client for Shoko Server (/signalr/shoko)."""
import base64
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse

from . import audit, config, engine, http_pool, telemetry

_SSL_CTX = ssl.create_default_context()
RS = "\x1e"


def _ws_encode_frame(opcode, payload_bytes, mask=True):
    b0 = 0x80 | (opcode & 0x0F)
    n = len(payload_bytes)
    mask_bit = 0x80 if mask else 0x00
    if n < 126:
        hdr = bytes([b0, mask_bit | n])
    elif n < 65536:
        hdr = bytes([b0, mask_bit | 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([b0, mask_bit | 127]) + struct.pack("!Q", n)
    if not mask:
        return hdr + payload_bytes
    mkey = os.urandom(4)
    masked = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload_bytes))
    return hdr + mkey + masked


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock):
    h = _recv_exact(sock, 2)
    fin = bool(h[0] & 0x80)
    opcode = h[0] & 0x0F
    masked = bool(h[1] & 0x80)
    length = h[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    mkey = _recv_exact(sock, 4) if masked else None
    data = _recv_exact(sock, length) if length else b""
    if masked and mkey:
        data = bytes(b ^ mkey[i & 3] for i, b in enumerate(data))
    return fin, opcode, data


def _handle_signalr_message(raw_txt, sock):
    for part in raw_txt.split(RS):
        part = part.strip()
        if not part:
            continue
        try:
            msg = json.loads(part)
        except Exception:
            continue
        mtype = msg.get("type")
        if mtype == 6:
            # SignalR keep-alive ping -> pong
            sock.sendall(_ws_encode_frame(0x1, (json.dumps({"type": 6}) + RS).encode("utf-8")))
            continue
        if mtype != 1:
            continue
        target = str(msg.get("target") or "")
        args = msg.get("arguments") or []
        ev = args[0] if args and isinstance(args[0], dict) else {}
        t_low = target.lower()

        if "filenotmatched" in t_low or "filematched" in t_low:
            telemetry.bump("signalr_" + ("file_not_matched" if "filenotmatched" in t_low else "file_matched"))
        if "filenotmatched" in t_low:
            rel = ev.get("RelativePath") or ev.get("FileName") or "file"
            config.diag_log("SIGNALR", f"FileNotMatched: {os.path.basename(str(rel))}")
            engine.schedule_webhook_scan(f"SignalR: {os.path.basename(str(rel))[:30]}", delay_sec=15)
        elif "filematched" in t_low:
            fid = ev.get("FileID") or ev.get("VideoLocalID")
            if fid and str(fid).isdigit():
                config.diag_log("SIGNALR", f"FileMatched #{fid} -> instant ED2K audit")
                audit.queue_file_audit(int(fid))


def _negotiate_hub():
    last_err = None
    for hub in ("/signalr/aggregate", "/signalr/shoko", "/signalr/events"):
        try:
            nqs = urllib.parse.urlencode({"negotiateVersion": "1", "access_token": config.SHOKO_KEY})
            neg = http_pool.http_json("POST", f"{config.SHOKO_URL}{hub}/negotiate?{nqs}", headers={"apikey": config.SHOKO_KEY}, payload=None, timeout=10)
            tok = neg.get("connectionToken") or neg.get("connectionId")
            if tok:
                return hub, tok
        except Exception as e:
            last_err = f"{hub}: {e}"
    raise RuntimeError(f"SignalR negotiate failed ({last_err})")


def _connect_and_listen():
    hub, token = _negotiate_hub()
    u = urllib.parse.urlsplit(config.SHOKO_URL)
    is_tls = u.scheme.lower() == "https"
    host = u.hostname
    port = u.port or (443 if is_tls else 80)
    qs = urllib.parse.urlencode({"id": token, "access_token": config.SHOKO_KEY})
    ws_path = f"{hub}?{qs}"

    raw_sock = socket.create_connection((host, port), timeout=15)
    sock = _SSL_CTX.wrap_socket(raw_sock, server_hostname=host) if is_tls else raw_sock
    try:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"apikey: {config.SHOKO_KEY}\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        hdr_buf = b""
        while b"\r\n\r\n" not in hdr_buf and len(hdr_buf) < 8192:
            ch = sock.recv(1024)
            if not ch:
                raise EOFError("Handshake closed")
            hdr_buf += ch
        status_line = hdr_buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if "101" not in status_line:
            raise RuntimeError(f"WebSocket upgrade rejected: {status_line}")

        # SignalR JSON protocol handshake
        sock.sendall(_ws_encode_frame(0x1, (json.dumps({"protocol": "json", "version": 1}) + RS).encode("utf-8")))
        sock.settimeout(90)
        config.set_state(signalr_connected=True)
        telemetry.bump("signalr_connects")
        print(f"[SIGNALR] Connected to Shoko {hub} (real-time FileMatched/FileNotMatched)")
        config.diag_log("SIGNALR", f"Connected to Shoko {hub}")

        frag = bytearray()
        while True:
            try:
                fin, op, data = _ws_read_frame(sock)
            except socket.timeout:
                # Send WebSocket ping to keep connection alive
                sock.sendall(_ws_encode_frame(0x9, b"ping"))
                continue
            if op == 0x8:  # Close
                break
            if op == 0x9:  # Ping -> Pong
                sock.sendall(_ws_encode_frame(0xA, data))
                continue
            if op == 0xA:  # Pong
                continue
            if op in (0x0, 0x1, 0x2):
                frag.extend(data)
                if fin:
                    txt = frag.decode("utf-8", errors="replace")
                    frag.clear()
                    _handle_signalr_message(txt, sock)
    finally:
        config.set_state(signalr_connected=False)
        try:
            sock.close()
        except Exception:
            pass


def signalr_loop():
    time.sleep(5)
    backoff = 10
    while True:
        try:
            _connect_and_listen()
            backoff = 10
        except Exception as e:
            config.set_state(signalr_connected=False)
            telemetry.bump("signalr_disconnects")
            print(f"[WARN] SignalR disconnected ({e}); retrying in {backoff}s...")
            time.sleep(backoff)
            backoff = min(60, backoff * 2)


def start_signalr_listener():
    t = threading.Thread(target=signalr_loop, daemon=True)
    t.start()
    return t
