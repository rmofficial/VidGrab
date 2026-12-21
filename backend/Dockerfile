# VidGrab backend — self-hosted container image.
# Build:  docker build -t vidgrab-backend ./backend
# Run:    docker run --rm -p 8000:8000 -v vidgrab-data:/data vidgrab-backend
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIDGRAB_DATA_DIR=/data \
    VIDGRAB_HOST=0.0.0.0 \
    VIDGRAB_PORT=8000 \
    PATH="/opt/venv/bin:$PATH"

# ffmpeg: merge HD video+audio and convert to MKV / MP3.
# nodejs: JavaScript runtime used by yt-dlp to unlock full YouTube formats.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg nodejs ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN python -m venv /opt/venv \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --create-home --uid 10001 vidgrab \
    && mkdir -p /data \
    && chown -R vidgrab:vidgrab /data /app
USER vidgrab

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "app"]
