---
title: glm2api
emoji: 🤖
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# glm2api

> **HuggingFace Space:** this repo is a Docker Space — the frontmatter above tells
> HF to build the root `Dockerfile` and expose port 7860. See `README_HF.md` for
> deploy steps. Enable **persistent storage** so the account DB at `/data` survives
> restarts.

An **OpenAI-compatible** API proxy in front of [chat.z.ai](https://chat.z.ai) (the
free GLM web chat). Point any OpenAI client at it and talk to GLM-4.7 / GLM-5.2 /
etc. — streaming, reasoning, and usage included.

```
OpenAI client ──▶ glm2api (FastAPI) ──▶ chat.z.ai /api/v2/chat/completions
                      │  signs request (X-Signature)
                      │  mints captcha via headless browser
                      └─ translates SSE ⇄ OpenAI chat.completions
```

Status: **working end-to-end.** Guest tokens reach `glm-4.7`; supply registered
tokens for `glm-5.2`/`glm-5.1`/`GLM-4.5`.

---

## How chat.z.ai works (what this proxy reproduces)

Requests to `POST /api/v2/chat/completions` pass through these gates, **in order**:

1. **Token** — `Authorization: Bearer <JWT>`. Anonymous guest tokens are free from
   `GET /api/v1/auths/` (no captcha). Guests can only invoke `glm-4.7`
   (`min_available_level=1`); higher-tier models need a registered account token.
2. **Client version** — header `X-FE-Version: prod-fe-1.1.66` (else HTTP-level
   `code 426`).
3. **Model-level gate** — guest tokens get `403 "Model not available for current
   user level"` for level-10 models *before* captcha is even checked.
4. **Captcha** — a single-use `captcha_verify_param` in the body, validated against
   Aliyun. **Mandatory** while the server's `enable_captcha` flag is on (it is).
5. **Signature** — header `X-Signature` (double HMAC-SHA256).

### Signature (`glm2api/signing.py`)

Reverse-engineered from `dre()`/`fre()` in the frontend bundle:

```
m   = floor(signature_timestamp_ms / 300000)              # 5-minute bucket
key = HMAC_SHA256("key-@@@@)))()((9))-xxxx&&&%%%%%", str(m))   # 64-hex, ASCII key
msg = sortedPayload + "|" + base64(utf8(prompt)) + "|" + str(ts)
X-Signature = HMAC_SHA256(key, msg)
```

`sortedPayload` = the three fields requestId, timestamp, user_id sorted by key:
`"requestId,<uuid>,timestamp,<ms>,user_id,<jwt id>"`. `prompt` is the trimmed text
of the last user message (also sent as `signature_prompt`). Verified bit-for-bit
against a real capture.

### Captcha (`captcha_worker.py`)

The captcha is Aliyun **TRACELESS** (no slider/puzzle), but it is **single-use** and
**cannot be forged or replayed server-side** — the device `data` blob is bound to a
`certifyId` issued inside a real browser session (verified: forged/replayed payloads
fail with `IllegalUserTag` / `F002` / `F008`). So a fresh param is minted **per
request** by a warm headless Chromium running Aliyun's real SDK:

* `context.route` serves a tiny harness page on the real `https://chat.z.ai` origin,
  loads `AliyunCaptcha.js`, calls `initAliyunCaptcha({SceneId:"didk33e0", region:"sgp",
  prefix:"no8xfe", mode:"popup", ...})`, and reads the base64 param from the SDK's
  `success` callback.
* One warm browser mints ~0.5 s/param, sustained, no rate-limiting observed.
* The GLM-facing param decodes to `{certifyId, sceneId:"didk33e0", isSign:true,
  securityToken}`.

### SSE translation (`glm2api/translate.py`)

Upstream is `data: {"type":"chat:completion","data":{...}}` framed on `\n\n`. Two
response shapes are handled:

* **Structured** (e.g. `glm-5.2`): `phase:"thinking"` → `reasoning_content`,
  `phase:"answer"` → `content`, separate clean buffers.
* **Legacy** (e.g. `glm-4.7`): one shared buffer with the chain-of-thought wrapped in
  `<details type="reasoning">…</details>`, edited cross-phase via `edit_index`. The
  translator detects this, splits reasoning from answer, and never leaks markup into
  `content`.

Also handled: `edit_content`/`edit_index` splices, the terminal `usage` event, and a
benign post-`done` `INTERNAL_ERROR` event (ignored).

---

## Quick start

```bash
cd glm2api
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium      # browser for the captcha worker

cp .env.example .env                        # edit as needed
.venv/bin/python -m glm2api                 # serves on :8788
```

Call it like OpenAI:

```bash
curl -s http://127.0.0.1:8788/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"glm-4.7","stream":true,
       "messages":[{"role":"user","content":"what is 2+2?"}]}'
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8788/v1", api_key="anything")
r = client.chat.completions.create(
    model="glm-4.7",
    messages=[{"role": "user", "content": "what is 2+2?"}],
)
print(r.choices[0].message.content)          # "Two plus two equals four."
# r.choices[0].message.reasoning_content      # the chain-of-thought
```

## Configuration (`.env`)

| Var | Default | Meaning |
|-----|---------|---------|
| `GLM2API_KEYS` | *(empty)* | API keys clients must present (Bearer). Empty = open. |
| `ZAI_UPSTREAM_TOKENS` | *(empty)* | Registered chat.z.ai JWT(s) for high-tier models. Empty = mint guest tokens (glm-4.7 only). |
| `CAPTCHA_PROVIDER` | `browser` | `browser` (headless mint), `manual` (file), or `none`. |
| `CAPTCHA_POOL_SIZE` | `2` | Warm browser workers. |
| `CAPTCHA_RETRIES` | `2` | Re-mint + retry on `FRONTEND_CAPTCHA_REQUIRED`. |
| `PORT` / `HOST` | `8788` / `0.0.0.0` | Listen address. |

## Endpoints

* `POST /v1/chat/completions` — streaming and non-streaming; supports `temperature`,
  `top_p`, `max_tokens`, `stop`, `stream_options.include_usage`, plus the extras
  `enable_thinking` (default true) and `reasoning_effort` (`low`…`max`, glm-5.2).
* `GET /v1/models` — live model list from upstream.
* `GET /health`

## Layout

```
glm2api/
  signing.py     X-Signature (double HMAC-SHA256)
  zai_client.py  token pool, fingerprint query, request build, SSE reader
  translate.py   z.ai SSE -> OpenAI (structured + legacy <details> modes)
  captcha.py     provider abstraction (browser / manual / none)
  server.py      FastAPI app
  config.py      env settings
captcha_worker.py  headless-browser TRACELESS captcha minter
tests/test_translate.py   translator tests (real captured streams)
```

## Tests

```bash
.venv/bin/python tests/test_translate.py
.venv/bin/python -m glm2api.signing          # signature oracle check
.venv/bin/python captcha_worker.py           # mint two params (self-test)
```

## Notes & limits

* Each completion mints one captcha (~0.5 s overhead). The browser worker is the
  throughput bottleneck; raise `CAPTCHA_POOL_SIZE` for concurrency.
* Guest chats are ephemeral; the proxy disables title/tag background tasks.
* This talks to an undocumented private API and may break if chat.z.ai changes its
  signing, captcha, or stream format. Use responsibly and within z.ai's terms.
