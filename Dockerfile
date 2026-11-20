# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# Base image pinned by tag and digest (Debian 13 "trixie", Python 3.12, same
# minor as the host venv the jobs ran on).
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# ---- build ----
# Pillow 9.5.0 (capped <9.6 by amazoncaptcha) has no cp312 wheel, so build the
# wheels here and install them offline in the runtime stage.
FROM ${PYTHON_IMAGE} AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev libjpeg62-turbo-dev zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*
COPY amazon/requirements.txt constraints.txt /src/
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r /src/requirements.txt -c /src/constraints.txt

# ---- runtime ----
FROM ${PYTHON_IMAGE}

ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="tnwks-finance-sync" \
      org.opencontainers.image.description="Simplifi to Firefly III sync and Amazon order enrichment jobs" \
      org.opencontainers.image.source="https://github.com/iT3E/tnwks-finance-sync" \
      org.opencontainers.image.url="https://github.com/iT3E/tnwks-finance-sync" \
      org.opencontainers.image.vendor="tnwks" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

# libjpeg is Pillow's only runtime library not already in the base image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libjpeg62-turbo \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 1000 app \
 && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin app \
 && mkdir -p /state \
 && chown 1000:1000 /state

RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    --mount=type=bind,source=amazon/requirements.txt,target=/tmp/requirements.txt \
    --mount=type=bind,source=constraints.txt,target=/tmp/constraints.txt \
    pip install --no-cache-dir --root-user-action=ignore --no-index --find-links /wheels \
      -r /tmp/requirements.txt -c /tmp/constraints.txt

# Explicit allowlist: code only, owned by root and read-only for the app user.
COPY entrypoint.sh sync_bridge.py selfcheck.py pgstate.py statefiles.py /app/
COPY amazon/main.py amazon/config.py amazon/db.py amazon/classifier.py \
     amazon/matcher.py amazon/scraper.py amazon/writer.py /app/amazon/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    TZ=America/Los_Angeles \
    STATE_DIR=/state

WORKDIR /app
USER 1000:1000
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["--help"]
