# syntax=docker/dockerfile:1.7

FROM scratch AS supercronic-amd64
ADD --checksum=sha256:e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f --chmod=0755 \
    https://github.com/aptible/supercronic/releases/download/v0.2.52/supercronic-linux-amd64 /supercronic

FROM scratch AS supercronic-arm64
ADD --checksum=sha256:24b5a952bd025cb4d49f900b9c68e3d7c525e155296b08457cb9bc6514be2a1d --chmod=0755 \
    https://github.com/aptible/supercronic/releases/download/v0.2.52/supercronic-linux-arm64 /supercronic

FROM supercronic-${TARGETARCH} AS supercronic

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS builder

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy \
    uv sync --locked --no-dev --no-install-project --python /usr/local/bin/python3


FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS runtime

ARG APP_UID=1000
ARG APP_GID=1000
ARG GIT_SHA=unknown

LABEL org.opencontainers.image.title="luxpower-optimizer" \
      org.opencontainers.image.description="Standalone read-only LuxPower inverter optimizer, scheduler, and HTTP monitoring API" \
      org.opencontainers.image.revision="${GIT_SHA}"

RUN set -eu; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates tzdata openssh-client; \
    rm -rf /var/lib/apt/lists/*; \
    ln -snf /usr/share/zoneinfo/Europe/London /etc/localtime; \
    echo "Europe/London" > /etc/timezone; \
    mkdir -p /etc/ssh/ssh_config.d; \
    printf 'GlobalKnownHostsFile /secrets/known_hosts\nUserKnownHostsFile /secrets/known_hosts\nUpdateHostKeys no\n' \
        > /etc/ssh/ssh_config.d/99-luxpower.conf; \
    chmod 0644 /etc/ssh/ssh_config.d/99-luxpower.conf; \
    groupadd --gid "${APP_GID}" luxpower; \
    useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin luxpower; \
    mkdir -p /app /data /config /secrets; \
    chown "${APP_UID}:${APP_GID}" /data

WORKDIR /app

COPY --from=supercronic /supercronic /usr/local/bin/supercronic
COPY --from=builder /app/.venv /app/.venv
COPY src ./src
COPY bin ./bin
COPY config ./config
COPY docs/db ./docs/db

RUN set -eu; \
    /app/.venv/bin/python3 -m compileall -q /app/src /app/bin; \
    chmod 0755 /app/bin/*.py

ENV TZ=Europe/London \
    LUXPOWER_GIT_SHA="${GIT_SHA}" \
    LUXPOWER_DATA_DIR=/data \
    LUXPOWER_CONFIG_DIR=/config \
    LUXPOWER_SECRETS_DIR=/secrets \
    LUXPOWER_STATUS_PORT=8080 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH="/app/.venv/bin:/usr/local/bin:/usr/bin:/bin"

USER luxpower

# Build-time invariants: crontab syntax/sync, runtime deps, CA bundle, and IANA Europe/London tzdata.
RUN set -eu; \
    supercronic -test /app/config/crontab; \
    python3 /app/bin/job_runner.py --check-crontab; \
    python3 -c "import ssl, websockets, luxpower; from zoneinfo import ZoneInfo; ZoneInfo('Europe/London'); assert ssl.create_default_context().cert_store_stats()['x509_ca'] > 50"

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-c", "import os, urllib.request; port = (os.environ.get('LUXPOWER_STATUS_PORT') or '').strip() or '8080'; urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=4).close()"]

ENTRYPOINT ["python3", "/app/bin/entrypoint.py"]
CMD ["serve"]
