# syntax=docker/dockerfile:1.4
# glm2api on Railway (Dockerfile build) — source lives IN this branch.
#
# Unlike the HF-Spaces Dockerfile (which clones the private repo at build time
# via a GIT_PAT BuildKit secret), Railway builds the repo checkout directly —
# so the app source is simply COPY'd in. No clone, no GIT_PAT.
#
# Runtime contract: Railway injects PORT and the app binds 0.0.0.0:$PORT
# (the ENV PORT below is only a fallback for non-Railway docker runs —
# Railway's injected value overrides image ENV).
# Persistence: mount a Railway volume at /data for the SQLite DB + state.
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive

# libatomic1 + libstdc++6: playwright's bundled node driver needs them
# (without libatomic1 the driver dies with exit 127 on slim-bookworm).
# procps: start.sh uses pgrep. xvfb + xauth: headed chromium captcha mints.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates xvfb xauth libatomic1 libstdc++6 procps \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 -s /bin/bash user \
    && mkdir -p /app /data \
    && chown -R 1000:1000 /app /data

WORKDIR /app
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Python deps first (layer stays cached while only app code changes).
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir \
        -r /app/requirements.txt \
        "uvicorn[standard]"

RUN playwright install --with-deps chromium \
    && chmod -R a+rx /ms-playwright

# App source from the branch checkout (see .dockerignore for exclusions).
COPY . /app
RUN rm -rf /app/data /app/.env /app/.venv \
    && chmod +x /app/start.sh \
    && chown -R 1000:1000 /app

# Xvfb runs as UID 1000 at runtime and cannot mkdir /tmp/.X11-unix itself
# (non-root); pre-create the socket dir so HEADED chromium mints keep working.
RUN mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix

# --- runtime ----------------------------------------------------------------
ENV PORT=8080 \
    HOST=0.0.0.0 \
    DATA_DIR=/data \
    CAPTCHA_MANUAL_FILE=/data/captcha_params.txt \
    PYTHONUNBUFFERED=1 \
    HOME=/home/user

USER 1000
CMD ["/app/start.sh"]
