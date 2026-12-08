FROM ghcr.io/astral-sh/uv:debian-slim

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV LANG=en_US.UTF-8
ENV MALLOC_ARENA_MAX=2
ENV PATH="/app/.venv/bin:$PATH"

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        build-essential \
        bash \
        git \
        curl \
        ca-certificates \
        locales && \
    locale-gen en_US.UTF-8 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . .
# Install exactly what uv.lock records; the build fails if the lock is stale.
RUN uv sync --locked
RUN chmod +x start.sh
CMD ["bash", "start.sh"]

# A wedged server (event loop stuck, Telegram clients gone) still looks "up" to
# Docker. /status answers without a login and without touching the database, so
# it is the honest signal that the process is alive; compose and Render then
# restart the container instead of serving errors for hours.
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/status" || exit 1
