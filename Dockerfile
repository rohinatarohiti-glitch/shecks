FROM python:3.12-slim

# Deno 2.x binary (required by yt-dlp 2026 for YouTube JS challenge solving)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# FFmpeg for MP4 merging, MP3 extraction, and timestamp clip cutting
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY app.py index.html ./

ENV PORT=10000
EXPOSE 10000

CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 2 --threads 4 --timeout 600 app:app"]
