# linuxdo-mcp, one site per container.
#
#   docker build -t linuxdo-mcp .                  # runtime: httpx/curl_cffi, no browser
#   docker build --target browser -t linuxdo-mcp . # adds Chromium + Xvfb for doctor --refresh
#
# The browser target needs --security-opt seccomp=unconfined at run time: Docker's
# default profile denies the user namespace Chromium's sandbox creates.
FROM python:3.14-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LINUXDO_CACHE_DIR=/data \
    PLAYWRIGHT_BROWSERS_PATH=/home/linuxdo/.cache/ms-playwright

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

# curl_cffi ships manylinux wheels, so no compiler or libcurl-dev is needed.
RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 linuxdo \
    && chmod 755 /home/linuxdo \
    && mkdir -p /data \
    && chown linuxdo:linuxdo /data

# The Cloudflare clearance is acquired by a headful Chromium. Xvfb supplies the
# display; the entrypoint starts it, so the container needs no host X socket.
FROM base AS browser

USER root

# libatomic1 is required by Playwright's bundled node before --with-deps can run.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ".[browser]" \
    && playwright install --with-deps chromium \
    && chown -R linuxdo:linuxdo /home/linuxdo/.cache \
    && mkdir -p /tmp/.X11-unix \
    && chmod 1777 /tmp/.X11-unix

COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh

USER linuxdo
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh", "linuxdo-mcp"]

# Default target: reads work, refreshes need a session.json from a browser host.
FROM base AS runtime

USER linuxdo
ENTRYPOINT ["linuxdo-mcp"]
