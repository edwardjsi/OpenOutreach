# ── Stage 1: build dependencies ─────────────────────────────────
FROM python:3.12-slim-bookworm AS deps

# PyPI's CDN occasionally stalls mid-build; give uv more patience and reuse
# downloaded wheels across builds through a BuildKit cache mount.
ENV UV_HTTP_TIMEOUT=120 \
    UV_HTTP_RETRIES=10 \
    UV_CACHE_DIR=/root/.cache/uv

RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN pip install uv

COPY ./requirements /requirements
ARG BUILD_ENV=production
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system -r /requirements/${BUILD_ENV}.txt

# ── Stage 2: runtime ────────────────────────────────────────────
FROM python:3.12-slim-bookworm AS runtime

# Copy installed Python packages from the build stage
COPY --from=deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

# Install Playwright Chromium to a shared path accessible by any user
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
ENV EDITOR=nano
# The Playwright CLI is a wrapper around a bundled Node driver that links
# against libatomic.so.1, which the slim image does not ship. It has to be
# installed first: `playwright install --with-deps` is executed by that same
# driver, so it cannot apt-install its way out of the missing library.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && playwright install --with-deps chromium

# VNC stack (started conditionally via ENABLE_VNC=true at runtime)
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        gosu xvfb x11vnc python3-websockify curl nano \
    && curl -fsSL https://github.com/novnc/noVNC/archive/refs/tags/v1.6.0.tar.gz \
        | tar -xz -C /opt \
    && mv /opt/noVNC-1.6.0 /opt/noVNC \
    && cp /opt/noVNC/vnc.html /opt/noVNC/index.html \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user (slim image doesn't ship one)
RUN useradd -m -u 1000 ubuntu

ARG APP_HOME=/app
WORKDIR ${APP_HOME}

COPY ./compose/linkedin/entrypoint /entrypoint
COPY ./compose/linkedin/start /start
RUN sed -i 's/\r$//g' /entrypoint /start && chmod +x /entrypoint /start

COPY --chown=ubuntu:ubuntu . ${APP_HOME}
RUN chown ubuntu:ubuntu ${APP_HOME}

ENTRYPOINT ["/entrypoint"]
CMD ["/start"]
