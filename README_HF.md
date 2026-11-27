# Deploying glm2api to HuggingFace Spaces (Docker)

This directory ships everything needed to run glm2api as a **Docker Space** with a
live, embeddable Chromium view (noVNC) so a human can solve the account-login
slide-captcha by dragging, right inside the browser.

```
                         HF Space (single container, runs as UID 1000)
  browser ──https──▶  nginx :7860 (PUBLIC, app_port)
                         ├── /          ─▶ uvicorn 127.0.0.1:7861  (glm2api.server:app)
                         └── /novnc/    ─▶ websockify 127.0.0.1:6080  (noVNC UI + WS)
                                              └─▶ x11vnc :5900 ─▶ Xvfb :99 ─▶ Chromium (headful)
```

All five processes run under **supervisord**. Nothing but nginx binds a public
port; VNC/uvicorn/websockify are bound to localhost and reached only through the
nginx reverse proxy.

---

## 1. Create the Space

1. New Space → **SDK: Docker** → *Blank* template.
2. Hardware: **CPU basic / free (2 vCPU · 16 GB)** is enough (see §5).
3. Push this repo (Dockerfile + supervisord.conf + nginx.conf + start.sh + the
   `glm2api/` app) to the Space's git remote.

## 2. Tell HF the public port is 7860

HF reads Space config from the **YAML frontmatter of `README.md`** (the repo's
top-level README, *not* this file). Prepend this block to `README.md`:

```yaml
---
title: glm2api
emoji: 🤖
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 7860
---
```

`app_port: 7860` is what makes HF route public traffic to nginx. (You can also
set it in the Space **Settings → App port** if you'd rather not edit README.md.)

## 3. Enable persistent storage at `/data`

Space **Settings → Persistent storage → enable** (the small free tier is fine).
HF mounts it at **`/data`**, owned by UID 1000. The container is configured with
`DATA_DIR=/data` and `CAPTCHA_MANUAL_FILE=/data/captcha_params.txt`, so the
SQLite DB, account state, and any harvested captcha params live on the mount and
survive restarts/rebuilds. `start.sh` only `mkdir -p`s `/data` — it never wipes
it, and the Dockerfile deletes the dev-only `./data` copy so it can't shadow the
mount.

> If you skip persistent storage the app still runs, but `/data` is ephemeral and
> you lose accounts/DB on every restart.

## 4. Set secrets / variables

In Space **Settings → Variables and secrets** (optional, all have defaults):

| Name                  | Purpose                                                       |
|-----------------------|---------------------------------------------------------------|
| `GLM2API_KEYS`        | Bearer keys clients must send (comma-sep). Empty = open.      |
| `ZAI_UPSTREAM_TOKENS` | Registered chat.z.ai JWT(s) for high-tier models.             |
| `CAPTCHA_PROVIDER`    | `browser` (default), `manual`, or `none`.                     |

Do **not** set `PORT`/`HOST`/`DISPLAY`/`DATA_DIR` — the Dockerfile pins them
(`PORT=7861`, `HOST=127.0.0.1`, `DISPLAY=:99`, `DATA_DIR=/data`).

## 5. What you'll see

- **App API**: `https://<user>-<space>.hf.space/` → the FastAPI app
  (`/health`, `/v1/models`, `/v1/chat/completions`).
- **Live browser**: `https://<user>-<space>.hf.space/novnc/vnc.html` → the noVNC
  client showing the headful Chromium on display `:99`.

### Embedding the browser in the admin dashboard

When the app serves an admin page, embed the live browser with:

```html
<iframe
  src="/novnc/vnc.html?autoconnect=true&resize=remote&path=novnc/websockify"
  style="width:100%;height:600px;border:0;"
  allow="clipboard-read; clipboard-write"></iframe>
```

**Exact iframe `src`:** `/novnc/vnc.html?autoconnect=true&resize=remote&path=novnc/websockify`

- `path=novnc/websockify` is the important bit: noVNC opens its WebSocket
  relative to the page, so behind the `/novnc/` proxy prefix it must point at
  `/novnc/websockify` (websockify serves the WS at `/websockify`, nginx maps
  `/novnc/` → `6080/`). Without it, noVNC tries `/websockify` at the site root
  and the connection fails.
- `autoconnect=true` skips the noVNC connect screen. `resize=remote` fits the
  1280×800 virtual screen into the iframe.

### The slide-captcha login, as the user experiences it

1. Admin clicks "Add account" → the app drives Chromium (headful, on `:99`) to
   the chat.z.ai login page.
2. The page renders **inside the noVNC iframe**. When the Aliyun **slider**
   captcha appears, the human **drags the puzzle piece** with their mouse —
   directly on the live view; the drag is forwarded to the real Chromium.
3. On success the app captures the session token and stores it under `/data`.

(The *completion* captcha — Aliyun TRACELESS — is solved automatically headless
by the existing `captcha_worker.py` pool on the same display; only the **login**
slider needs a human, which is exactly what noVNC is here for.)

## 6. Resource fit — HF free tier (2 vCPU / 16 GB)

Comfortable fit. Rough idle/active footprint:

| Process            | RAM (typical) | Notes                                         |
|--------------------|---------------|-----------------------------------------------|
| Xvfb :99           | ~40–80 MB     | 1280×800×24 single screen                     |
| x11vnc             | ~20–40 MB     | idle until a noVNC client connects            |
| websockify/noVNC   | ~20–40 MB     | python relay                                  |
| Chromium (headful) | ~300–600 MB   | one warm context; spikes during login pages   |
| uvicorn + app      | ~150–300 MB   | +opencv/numpy for captcha image matching      |
| nginx              | ~10 MB        |                                               |

Total well under 16 GB even with the captcha pool warm. CPU: Chromium is the
only real consumer; 2 vCPU handles a single warm context plus occasional login.

**Things to watch / gotchas:**
- **`/dev/shm`**: Chromium can exhaust the default small `/dev/shm`. The captcha
  worker already launches with `--disable-dev-shm-usage` and `--no-sandbox`,
  which is the right config for a container (HF gives no extra `--shm-size`
  control). Keep those flags for any headful login launch too.
- **`CAPTCHA_POOL_SIZE`**: defaults to 2 warm contexts. On the free tier keep it
  ≤2; each extra context is another ~300 MB Chromium.
- **noVNC has no password** (`x11vnc -nopw -localhost`). It's only reachable via
  the `/novnc/` proxy, so **protect it at the app layer** (the admin page should
  be behind auth) — anyone who can load `/novnc/` can drive the browser.
- **Cold start**: first build pulls the Playwright image (~1–2 GB) and runs
  `playwright install chromium`; expect a few minutes. Subsequent boots are fast.
- **Permissions**: everything runs as UID 1000; the Dockerfile chowns `/app`,
  `/data`, and the nginx/supervisor log+runtime dirs to 1000 so non-root works.

## 7. Local smoke test

```bash
docker build -t glm2api-hf .
docker run --rm -p 7860:7860 -v "$PWD/_localdata:/data" glm2api-hf
# then:
#   curl localhost:7860/health
#   open http://localhost:7860/novnc/vnc.html?autoconnect=true&path=novnc/websockify
```
