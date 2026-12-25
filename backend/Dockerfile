# Multi-stage production container for KiranaFlow AI backend (CPU ONNX Runtime + OCR)
FROM python:3.11-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    HOME=/home/kiranaflow

# System dependencies: Tesseract OCR, OpenGL/GLib for OpenCV, curl for healthchecks
RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Create unprivileged service user
RUN groupadd -r -g 10001 kiranaflow \
    && useradd -r -u 10001 -g kiranaflow -m -d /home/kiranaflow kiranaflow

WORKDIR /app

COPY requirements.lock ./
RUN pip install --upgrade pip && pip install -r requirements.lock

COPY --chown=kiranaflow:kiranaflow . .

# The SigLIP encoder is too large for git. It is fetched at build time and checksum-verified.
# Without it, production refuses assessments (see /health/ready).
ARG SIGLIP_MODEL_URL=""
ARG SIGLIP_MODEL_SHA256=""
RUN if [ -n "$SIGLIP_MODEL_URL" ]; then \
        curl -fsSL "$SIGLIP_MODEL_URL" -o models/siglip_vision.onnx \
        && echo "$SIGLIP_MODEL_SHA256  models/siglip_vision.onnx" | sha256sum -c - ; \
    fi

RUN mkdir -p /app/data /app/temp_uploads /app/temp_uploads/_report_thumbs /app/.osm_cache /app/.ultralytics_cache \
    && chown kiranaflow:kiranaflow /app /app/data /app/temp_uploads /app/temp_uploads/_report_thumbs /app/.osm_cache /app/.ultralytics_cache

USER kiranaflow

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://localhost:8000/health/live || exit 1

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn api:app --host 0.0.0.0 --port ${PORT:-8000}"]
