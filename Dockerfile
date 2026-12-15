FROM ollama/ollama:latest

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    OLLAMA_HOST=127.0.0.1:11434 \
    OLLAMA_URL=http://127.0.0.1:11434 \
    OLLAMA_MODEL=qwen3:8b \
    OLLAMA_REASON_MODEL=qwen3:30b \
    OLLAMA_MAX_LOADED_MODELS=1 \
    OLLAMA_NUM_PARALLEL=1 \
    OLLAMA_KEEP_ALIVE=2m \
    OLLAMA_GPU_OVERHEAD=1610612736 \
    AUTO_PULL_MODEL=true \
    PORT=8766

RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app.py /app/app.py
COPY matcher /app/matcher
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && python3 -m compileall -q /app

VOLUME ["/data", "/root/.ollama"]
EXPOSE 8766

ENTRYPOINT ["/entrypoint.sh"]
