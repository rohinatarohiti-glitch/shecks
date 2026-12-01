FROM python:3.12-slim

# Deno binary required by yt-dlp for YouTube JS challenge solving
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# FFmpeg + CA certificates for MP4 merging, MP3 audio, and clip cutting
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --upgrade -r requirements.txt

COPY app.py index.html ./

ENV PORT=10000
EXPOSE 10000

# 1 worker keeps memory safely under Render Free tier's 512 MB RAM limit
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 4 --timeout 300 app:app"]
