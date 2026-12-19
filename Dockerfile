FROM python:3.11-slim-bookworm

ARG CRISPASR_VERSION=v0.8.61
ARG CRISPASR_TARBALL_URL=https://github.com/CrispStrobe/CrispASR/releases/download/${CRISPASR_VERSION}/crispasr-linux-x86_64.tar.gz

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CRISPASR_BIN=/opt/crispasr/crispasr \
    VOICE_DESIGN_MODEL_DIR=/models \
    LD_LIBRARY_PATH=/opt/crispasr

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# CrispASR single binary + bundled shared libs (linux-x86_64, v0.8.61).
RUN mkdir -p /opt/crispasr \
 && curl -fsSL "$CRISPASR_TARBALL_URL" \
  | tar -xz --strip-components=1 -C /opt/crispasr \
 && chmod +x /opt/crispasr/crispasr

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8093

# /health returns 503 while the model files are missing -> container shows unhealthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8093/health', timeout=4)"

# Single worker: the synthesis gate (one request at a time) is in-process.
CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8093", "--workers", "1"]
