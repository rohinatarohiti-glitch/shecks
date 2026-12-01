FROM python:3.12-slim

# Install FFmpeg and certificates for 1080p / 2K / 4K muxing & timestamp clipping
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY server.py .

ENV PORT=10000
EXPOSE 10000

# Gunicorn with long timeout for 4K downloads & multi-clip batch jobs
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 2 --threads 4 --timeout 600 server:app"]
