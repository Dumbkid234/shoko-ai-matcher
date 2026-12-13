#!/bin/bash
set -euo pipefail

OLLAMA_PID=""
APP_PID=""

cleanup() {
  echo "[entrypoint] Shutting down cleanly..."
  [ -n "$APP_PID" ] && kill -TERM "$APP_PID" 2>/dev/null || true
  [ -n "$OLLAMA_PID" ] && kill -TERM "$OLLAMA_PID" 2>/dev/null || true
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

echo "[entrypoint] Starting Shoko AI Matcher..."
python3 /app/app.py &
APP_PID=$!
wait "$APP_PID"
