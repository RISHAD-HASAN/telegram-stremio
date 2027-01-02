# The package for users: only what the server needs to run, see .dockerignore
FROM python:3.13-slim
LABEL org.opencontainers.image.source="https://github.com/RISHAD-HASAN/telegram-stremio" \
      org.opencontainers.image.description="Your Telegram channels as a film and series library for Stremio, Nuvio and mpv" \
      org.opencontainers.image.licenses="GPL-3.0"

WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY LICENSE configure.py ./
COPY Backend Backend

# Everything the server writes goes to /data: the library, the log and the lists of anime ids.
# A reverse proxy on the same machine reaches the server from Docker's own network, so its headers are trusted.
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 HOST=0.0.0.0 DATA_DIR=/data EPISODE_MAPS_CACHE=/data/episode_maps \
    FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12
RUN python -m compileall -q Backend && useradd --uid 1000 server && install -d -o server /data
USER server
WORKDIR /data
VOLUME /data
EXPOSE 8000
STOPSIGNAL SIGINT
CMD ["python", "-m", "Backend"]
