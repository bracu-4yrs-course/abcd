# glm2api — Railway deploy

This branch (`railway`) is cut from `feat/tor-egress` and is wired for a plain
Railway **Dockerfile build**: the app source is baked into the image (`COPY`),
so there is no build-time `git clone` and no `GIT_PAT` secret to configure.

## Deploy

1. Railway → New Project → **Deploy from GitHub repo** → pick `Sexlovr/glm2api`,
   branch **`railway`**. Railway detects the root `Dockerfile` and builds it.
2. Settings → Networking → **Generate Domain** to make it public (Railway injects
   `PORT`; the app binds `0.0.0.0:$PORT` — no code change needed).
3. Optional: Settings → Volumes → mount a volume at **`/data`** (SQLite DB,
   proxy list, state persist across deploys; without it data is ephemeral).
4. Optional env vars (Variables tab; all have working defaults):
   - `GLM2API_KEYS` — comma-separated API keys clients must present (empty = open).
   - `ZAI_UPSTREAM_TOKENS` — chat.z.ai JWTs for high-tier models.
   - The tor-egress outbound proxies are configured in the dashboard (persisted
     in `/data`), not via env.

## Image contents

- python:3.12-slim-bookworm + `libatomic1`/`libstdc++6` (playwright's node
  driver), `xvfb`+`xauth` (headed captcha mints), `procps` (pgrep in start.sh).
- Chromium via `playwright install --with-deps chromium`.
- Runs as UID 1000, entrypoint `/app/start.sh` (Xvfb + uvicorn single process).
