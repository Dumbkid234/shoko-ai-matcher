#!/bin/bash
set -euo pipefail

OLLAMA_PID=""
APP_PID=""
LLAMA_SUP_PID=""

cleanup() {
  echo "[entrypoint] Shutting down cleanly..."
  [ -n "$APP_PID" ] && kill -TERM "$APP_PID" 2>/dev/null || true
  [ -n "$OLLAMA_PID" ] && kill -TERM "$OLLAMA_PID" 2>/dev/null || true
  [ -n "$LLAMA_SUP_PID" ] && kill -TERM "$LLAMA_SUP_PID" 2>/dev/null || true
  pkill -TERM -f /opt/llama-cpp/llama-server 2>/dev/null || true
  wait || true
}
trap cleanup SIGTERM SIGINT

OLLAMA_URL="${OLLAMA_URL:-http://127.0.0.1:11434}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3:8b}"
AUTO_PULL_MODEL="${AUTO_PULL_MODEL:-true}"

case "$OLLAMA_URL" in
  http://127.0.0.1*|http://localhost*)
    echo "[entrypoint] Starting bundled Ollama server..."
    ollama serve &
    OLLAMA_PID=$!
    for _ in $(seq 1 30); do
      if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=2)" 2>/dev/null; then
        break
      fi
      sleep 1
    done
    if [ "$AUTO_PULL_MODEL" = "true" ]; then
      if ! ollama list 2>/dev/null | awk '{print $1}' | grep -qE "^${OLLAMA_MODEL}(:latest)?$"; then
        echo "[entrypoint] Pulling Ollama model '${OLLAMA_MODEL}' into /root/.ollama..."
        ollama pull "$OLLAMA_MODEL" || echo "[WARN] Model pull failed; will retry on next restart"
      fi
    fi
    ;;
  *)
    echo "[entrypoint] Using external Ollama at $OLLAMA_URL (bundled Ollama skipped)"
    ;;
esac

# Bundled llama.cpp server (optional): a GGUF model in /models, e.g. a mixture-of-experts model split across GPU and CPU.
# The matcher sends its AI calls here and falls back to Ollama whenever this server is down.
LLAMA_MODEL="${LLAMA_MODEL:-}"
if [ -n "$LLAMA_MODEL" ]; then
  if [ ! -f "$LLAMA_MODEL" ] && [ -n "${LLAMA_MODEL_URL:-}" ]; then
    echo "[entrypoint] Downloading $(basename "$LLAMA_MODEL") (resumable) in the background..."
  fi
  (
    while true; do
      if [ ! -f "$LLAMA_MODEL" ]; then
        if [ -n "${LLAMA_MODEL_URL:-}" ]; then
          python3 - "$LLAMA_MODEL_URL" "$LLAMA_MODEL" <<'PY' || echo "[WARN] llama.cpp model download failed; retrying in 10 minutes"
import os, sys, urllib.request
url, dst = sys.argv[1], sys.argv[2]
os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
part = dst + ".part"
have = os.path.getsize(part) if os.path.exists(part) else 0
req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
with urllib.request.urlopen(req, timeout=60) as r, open(part, "ab" if have and r.status == 206 else "wb") as f:
    while True:
        b = r.read(8 << 20)
        if not b:
            break
        f.write(b)
os.replace(part, dst)
print(f"[entrypoint] Downloaded {dst}")
PY
        fi
        [ -f "$LLAMA_MODEL" ] || { sleep 600; continue; }
      fi
      echo "[entrypoint] Starting bundled llama.cpp server: $(basename "$LLAMA_MODEL") on 127.0.0.1:${LLAMA_PORT:-8081}"
      # a vision file next to the model (mmproj*.gguf) lets it look at posters; kept off the graphics card, Jellyfin needs that
      # never more threads than this container may use: 16 on 8 made every answer several times slower
      CPUS="$(nproc)"; THREADS=""
      ASKED="$(printf '%s' " ${LLAMA_ARGS:-}" | sed -nE 's/.* (--threads|-t)[ =]([0-9]+).*/\2/p')"
      if [ -n "$ASKED" ] && [ "$ASKED" -gt "$CPUS" ]; then THREADS="--threads $CPUS"; echo "[entrypoint] llama.cpp: $CPUS threads instead of $ASKED (all this container has)"; fi
      VISION=""
      for f in "$(dirname "$LLAMA_MODEL")"/mmproj*.gguf; do [ -f "$f" ] && VISION="--mmproj $f --no-mmproj-offload"; done
      # shellcheck disable=SC2086
      LD_LIBRARY_PATH=/opt/llama-cpp:/usr/lib/ollama/cuda_v12 /opt/llama-cpp/llama-server -m "$LLAMA_MODEL" $VISION \
        --alias "$(basename "$LLAMA_MODEL" .gguf)" --jinja --gpu-layers 99 --parallel 1 \
        --host 127.0.0.1 --port "${LLAMA_PORT:-8081}" ${LLAMA_ARGS:-} $THREADS > /tmp/llama-server.log 2>&1 || true
      echo "[WARN] llama.cpp server stopped (see /tmp/llama-server.log); restarting in 15 s"
      sleep 15
    done
  ) &
  LLAMA_SUP_PID=$!
  export LLM_OPENAI_URL="${LLM_OPENAI_URL:-http://127.0.0.1:${LLAMA_PORT:-8081}}"
  export LLM_OPENAI_MODEL="${LLM_OPENAI_MODEL:-$(basename "$LLAMA_MODEL" .gguf)}"
  if [ -f "$LLAMA_MODEL" ]; then
    for _ in $(seq 1 90); do
      if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${LLAMA_PORT:-8081}/health', timeout=2)" 2>/dev/null; then
        echo "[entrypoint] llama.cpp server is ready"
        break
      fi
      sleep 2
    done
  fi
fi

echo "[entrypoint] Starting Shoko AI Matcher..."
python3 /app/app.py &
APP_PID=$!
# a frozen app never exits, so nothing would restart it: ten minutes without an answer end it, and the container's
# restart policy (--restart=on-failure) starts it again
(
  sleep 300; MISSED=0
  while kill -0 "$APP_PID" 2>/dev/null; do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT:-8766}/api/jobs', timeout=30)" 2>/dev/null; then MISSED=0; else MISSED=$((MISSED+1)); fi
    if [ "$MISSED" -ge 10 ]; then echo "[WARN] No answer from the matcher for 10 minutes: ending it so it is started again"; kill -9 "$APP_PID"; exit 0; fi
    sleep 60
  done
) &
wait "$APP_PID"
