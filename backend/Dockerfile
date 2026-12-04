# API and worker image (same image, different command). FFmpeg is only ever invoked by the worker.
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY das ./das
COPY migrations ./migrations
ARG EXTRAS=""
RUN pip install ".${EXTRAS}" && useradd --system --uid 10001 --home /app das && mkdir -p /work && chown das /work
USER das
ENV WORK_DIR=/work
EXPOSE 8000
CMD ["uvicorn", "das.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
