# GLM browser-native client (`browser/`)

Call **chat.z.ai (GLM)** directly from the browser — token mint, Aliyun captcha
mint, request signing, the completion fetch, and SSE parsing all run **in the
page**, so the upstream request leaves from the **end user's residential IP**.

No server proxy, no datacenter IP to get flagged, and it **scales per-user**:
every visitor's browser makes its own calls from its own IP.

## Why this works (verified 2026-06)

| Gate | Status |
|---|---|
| CORS on `/api/v2/chat/completions` | **open** — server reflects any `Origin` and allows `authorization, x-fe-version, x-region, x-signature` |
| Guest-token mint `/api/v1/auths/` | `access-control-allow-origin: *` |
| Signature (`X-Signature`) | pure-JS double HMAC-SHA256 (port of `glm2api/signing.py`) |
| Aliyun captcha (scene `didk33e0`) | **not origin-locked** — a blob minted on *any* origin is accepted by chat.z.ai |

Proof tests: `tests/test_browser_native.py`, `tests/test_userscript_endpoint.py`
(both run a real completion from `https://example.com` in headless Chromium).

## Files

- **`glm-client.js`** — zero-dependency client. `window.GLM`:
  - `GLM.complete({prompt|messages, model, token?, enableThinking?, onDelta, onThinking}) → Promise<string>`
  - `GLM.streamCompletion(opts)` → async iterator of `{phase:'answer'|'thinking', delta, text, done}`
  - `GLM.mintGuestToken()`, `GLM.mintCaptcha()`, `GLM.signRequest(...)`
- **`demo.html`** — a complete chat UI using `glm-client.js`. Host it anywhere you
  control (your own hub, GitHub Pages, the HF Space) and chat — guaranteed to work
  because you own the page's CSP.
- **`glm-openai.user.js`** — Tampermonkey userscript that exposes GLM as a
  **virtual OpenAI endpoint**. Point any browser-side OpenAI client at the sentinel
  URL and it's served in-page from your IP.

## The big one: browser-worker hub (universal, no per-client setup)

`glm2api/worker.py` + the `/worker` page + the `/worker/ws` WebSocket turn an open
Space tab into the proxy's **egress**. Open `https://<your-space>/worker` (logged
in) and keep it open: it registers over a WebSocket, and the server then routes
**every** `/v1` completion through that tab, which runs the chat.z.ai call from
**your** browser's IP via `glm-client.js`. Close the tab and the proxy
transparently falls back to its own server-side egress.

Why this is the best answer to "use my IP wherever completions happen":
- **Any** client works unchanged — JanitorAI, SillyTavern-as-a-server, scripts,
  agents — they just point at `https://<your-space>/v1`. No userscript, no CSP
  fights, no per-app integration.
- Account **rotation, captcha-retry, and the OpenAI translator all stay on the
  server** (`server._attempt_streams`); the tab is pure egress + captcha mint.
- Proven end-to-end with the server's own captcha disabled
  (`tests/test_worker_e2e.py`): a `/v1` completion is fulfilled solely by the tab,
  from the browser's IP.

Open the worker tab from the dashboard's **"Browser worker"** card (Overview).

## Three ways to use the client directly

### 1. Your own hub / page (most robust)
```html
<script src="glm-client.js"></script>
<script>
  const text = await GLM.complete({ prompt: "hi", onDelta: d => append(d) });
</script>
```
You control the CSP, so the Aliyun SDK + chat.z.ai fetch always load. This is the
clean path for a self-hosted JanitorAI-style hub.

### 2. JanitorAI / any browser OpenAI client (userscript)
Install `glm-openai.user.js` in Tampermonkey, then in the client set:
- **Base URL:** `https://glm.userjs/v1`  (fake host — intercepted in-page)
- **API key:** anything, or a chat.z.ai account JWT to unlock `glm-5.2` etc.
- **Model:** `glm-4.7` (guest) or `glm-5.2` (needs token)

⚠️ Works only if the host page's CSP allows `o.alicdn.com` (captcha SDK) and
`chat.z.ai`. JanitorAI currently does. For a strict-CSP site, use an iframe-bridge
(host `glm-client.js` on a permissive origin and `postMessage` to it).

### 3. Tokens & models
- **Guest** (auto-minted): `glm-4.7` only.
- **Account** (`glm-5.2`, `GLM-5.1`, …): pass a chat.z.ai JWT as `token` / the
  client's API key. The JWT never expires.

## Relationship to the server proxy
The Python proxy (`glm2api/`) is still the right tool for **non-browser** OpenAI
clients (server-to-server) and for centralized account-rotation. The browser
client is the answer when you want **per-user residential IPs** and zero egress
cost. They share the same signing/captcha/request shape.
