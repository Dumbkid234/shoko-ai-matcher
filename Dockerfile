# llama.cpp's CUDA server, pinned to the build tested with Qwen3.6-35B-A3B (Dec 2026). Its CUDA 12.8 runtime libraries
# come from Ollama's image (/usr/lib/ollama/cuda_v12); NCCL and libgomp are taken from the llama.cpp image.
FROM ghcr.io/ggml-org/llama.cpp:server-cuda@sha256:bd2da299042a1d169a7ca237a2a87b99473ee18829c44900518c62cdcde19772 AS llamacpp

# Pinned: llama.cpp above uses this image's CUDA 12 libraries, so an Ollama update that moves them would stop the main
# model without a word. Raise it on purpose, then check that /tmp/llama-server.log starts cleanly.
FROM ollama/ollama:0.40.25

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
    LLAMA_MODEL= \
    LLAMA_MODEL_URL= \
    LLAMA_PORT=8081 \
    LLAMA_ARGS="--n-cpu-moe 40 --ctx-size 32768 -b 2048 -ub 512 --flash-attn on --threads 16" \
    PORT=8766

# ffmpeg and tesseract: is there English text in the picture of a file without subtitle tracks? (matcher/subcheck.py)
RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 ca-certificates ffmpeg tesseract-ocr tesseract-ocr-eng && \
    rm -rf /var/lib/apt/lists/*

COPY --from=llamacpp /app /opt/llama-cpp
COPY --from=llamacpp /lib/x86_64-linux-gnu/libnccl.so.2.25.1 /opt/llama-cpp/libnccl.so.2
COPY --from=llamacpp /lib/x86_64-linux-gnu/libgomp.so.1.0.0 /opt/llama-cpp/libgomp.so.1

WORKDIR /app
COPY app.py /app/app.py
COPY matcher /app/matcher
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && python3 -m compileall -q /app

VOLUME ["/data", "/root/.ollama", "/models"]
EXPOSE 8766

ENTRYPOINT ["/entrypoint.sh"]
