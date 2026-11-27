/*!
 * glm-client.js — call chat.z.ai (GLM) DIRECTLY from the browser.
 * ----------------------------------------------------------------------------
 * Zero dependencies. Everything — guest-token mint, Aliyun captcha mint, request
 * signing, the completion fetch, SSE parsing — runs in the page, so the upstream
 * call leaves from the END USER's residential IP. No server proxy, no IP block,
 * and it scales per-user (every browser uses its own IP).
 *
 * This is viable because (verified 2026-06): chat.z.ai reflects any Origin in its
 * CORS headers AND accepts a captcha blob minted from any origin (Aliyun scene
 * `didk33e0` is not domain-locked). See glm2api/zai_client.py + signing.py — this
 * is a faithful browser port of that client.
 *
 * Usage:
 *   const text = await GLM.complete({
 *     prompt: "write a haiku about cats",
 *     onDelta: (d) => term.append(d),     // streaming answer tokens
 *   });
 *
 *   // or full control:
 *   const token = await GLM.mintGuestToken();          // or pass your own account JWT
 *   for await (const ev of GLM.streamCompletion({ token, messages, model:"glm-4.7" }))
 *     console.log(ev.delta);
 */
(function (root) {
  "use strict";

  // ── config (mirrors glm2api/config.py + captcha_worker.py) ──────────────────
  const BASE = "https://chat.z.ai";
  const FE_VERSION = "prod-fe-1.1.79";
  const X_REGION = "overseas";
  const SECRET = "key-@@@@)))()((9))-xxxx&&&%%%%%";
  const BUCKET_MS = 5 * 60 * 1000;

  // Aliyun TRACELESS captcha (chat.z.ai's exact scene)
  const CAP = {
    sdk: "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js",
    sceneId: "didk33e0",
    region: "sgp",
    prefix: "no8xfe",
    mode: "popup",
    logo: "https://z-cdn.chatglm.cn/z-ai/static/logo.svg",
  };

  const enc = new TextEncoder();

  // ── errors ──────────────────────────────────────────────────────────────────
  class GLMError extends Error {
    constructor(detail, code) {
      super(typeof detail === "string" ? detail : JSON.stringify(detail));
      this.detail = detail;
      this.code = code;
    }
  }
  class GLMCaptchaRejected extends GLMError {}
  // z.ai's per-IP frequency limit answers with a big HTML page (any status, no
  // JSON, usually not even a 429). The worker tab maps it to kind:"blocked" so
  // the server cools THIS IP down for a day and rotates to another egress.
  class GLMBlocked extends GLMError {}

  // ── small utils ───────────────────────────────────────────────────────────────
  function b64bytes(bytes) {
    let s = "";
    const CH = 0x8000;
    for (let i = 0; i < bytes.length; i += CH) s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
    return btoa(s);
  }
  const b64utf8 = (str) => b64bytes(enc.encode(str));

  function b64urlToStr(b64url) {
    let s = String(b64url).replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    const bin = atob(s);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new TextDecoder().decode(bytes);
  }
  function userIdOf(token) {
    try { return JSON.parse(b64urlToStr(String(token).split(".")[1])).id || ""; }
    catch (e) { return ""; }
  }
  const uuid = () =>
    (crypto.randomUUID ? crypto.randomUUID()
      : "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
          const r = (Math.random() * 16) | 0; return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
        }));

  async function hmacHex(keyBytes, msgBytes) {
    const k = await crypto.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const sig = await crypto.subtle.sign("HMAC", k, msgBytes);
    const u = new Uint8Array(sig);
    let h = "";
    for (let i = 0; i < u.length; i++) h += u[i].toString(16).padStart(2, "0");
    return h;
  }

  // ── signing (double HMAC-SHA256 — port of signing.py) ─────────────────────────
  async function signRequest(prompt, requestId, userId, ts) {
    const sorted = `requestId,${requestId},timestamp,${ts},user_id,${userId}`;
    const msg = `${sorted}|${b64utf8(prompt)}|${ts}`;
    const bucket = Math.floor(ts / BUCKET_MS);
    const derivedHex = await hmacHex(enc.encode(SECRET), enc.encode(String(bucket)));
    return await hmacHex(enc.encode(derivedHex), enc.encode(msg)); // key = the 64-hex ASCII string
  }

  // ── guest token ───────────────────────────────────────────────────────────────
  async function mintGuestToken() {
    const r = await fetch(`${BASE}/api/v1/auths/`, { headers: { Accept: "application/json" } });
    if (!r.ok) throw new GLMError(`token mint HTTP ${r.status}`, r.status);
    const j = await r.json();
    if (!j.token) throw new GLMError("token mint: no token in response");
    return j.token;
  }

  // ── captcha mint (Aliyun TRACELESS, in-page) ──────────────────────────────────
  let _sdkLoading = null;
  function _loadSdk() {
    if (root.initAliyunCaptcha) return Promise.resolve();
    if (_sdkLoading) return _sdkLoading;
    _sdkLoading = new Promise((res, rej) => {
      const s = document.createElement("script");
      s.src = CAP.sdk;
      s.onload = () => res();
      s.onerror = () => { _sdkLoading = null; rej(new GLMError("Aliyun SDK load failed")); };
      document.head.appendChild(s);
    });
    return _sdkLoading;
  }
  function _ensureEls() {
    if (!document.getElementById("glm-captcha-el")) {
      const d = document.createElement("div");
      d.id = "glm-captcha-el";
      d.style.cssText = "position:absolute;left:-99999px;top:-99999px;width:0;height:0;overflow:hidden;pointer-events:none";
      document.body.appendChild(d);
    }
    if (!document.getElementById("glm-captcha-btn")) {
      const b = document.createElement("button");
      b.id = "glm-captcha-btn"; b.type = "button"; b.setAttribute("aria-hidden", "true"); b.tabIndex = -1;
      b.style.cssText = "position:absolute;left:-99999px;top:-99999px;width:1px;height:1px;opacity:0";
      document.body.appendChild(b);
    }
  }

  async function mintCaptcha(timeoutMs = 30000) {
    root.AliyunCaptchaConfig = { region: CAP.region, prefix: CAP.prefix };
    _ensureEls();
    await _loadSdk();
    if (!root.initAliyunCaptcha) throw new GLMError("initAliyunCaptcha missing after SDK load");

    return new Promise((resolve, reject) => {
      let done = false;
      const to = setTimeout(() => { if (!done) { done = true; reject(new GLMError("captcha mint timeout")); } }, timeoutMs);
      const finish = (fn, v) => { if (done) return; done = true; clearTimeout(to); fn(v); };
      try {
        root.initAliyunCaptcha({
          SceneId: CAP.sceneId,
          mode: CAP.mode,
          element: "#glm-captcha-el",
          button: "#glm-captcha-btn",
          captchaLogoImg: CAP.logo,
          language: "en",
          timeout: 10000,
          delayBeforeSuccess: false,
          // 3.0 TRACELESS: SDK auto-completes and calls success() with
          // base64(JSON({certifyId, sceneId, isSign:true, securityToken})).
          success: (param) => finish(resolve, param),
          fail: (e) => finish(reject, new GLMError("captcha fail: " + (typeof e === "string" ? e : JSON.stringify(e || "")))),
          onError: () => { /* often non-fatal; let timeout/fail handle it */ },
          getInstance: () => {
            const btn = document.getElementById("glm-captcha-btn");
            if (btn) btn.click(); // start the round
          },
        });
      } catch (e) {
        finish(reject, e instanceof GLMError ? e : new GLMError(String(e && e.message || e)));
      }
    });
  }

  // ── message helpers (port of zai_client.py) ───────────────────────────────────
  function msgText(content) {
    if (typeof content === "string") return content;
    if (Array.isArray(content))
      return content.filter((p) => p && p.type === "text").map((p) => p.text || "").join(" ");
    return "";
  }
  function lastUserText(messages) {
    for (let i = messages.length - 1; i >= 0; i--)
      if (messages[i].role === "user") return msgText(messages[i].content).trim();
    return "";
  }
  function foldSystem(messages) {
    const sys = messages.filter((m) => m.role === "system").map((m) => msgText(m.content).trim()).filter(Boolean).join("\n\n");
    if (!sys) return messages;
    const rest = messages.filter((m) => m.role !== "system");
    const out = []; let injected = false;
    for (const m of rest) {
      if (!injected && m.role === "user") {
        const c = m.content;
        const nc = Array.isArray(c) ? [{ type: "text", text: sys + "\n\n" }, ...c]
                                    : (sys + "\n\n" + (typeof c === "string" ? c : "")).replace(/\s+$/, "");
        out.push(Object.assign({}, m, { content: nc })); injected = true;
      } else out.push(m);
    }
    if (!injected) out.unshift({ role: "user", content: sys });
    return out;
  }

  function buildQuery(token, uid, ts, requestId) {
    return {
      timestamp: String(ts), requestId, user_id: uid, version: "0.0.1", platform: "web",
      token, user_agent: navigator.userAgent, language: "en-US", languages: "en-US",
      timezone: "Asia/Dhaka", cookie_enabled: "true", screen_width: "360", screen_height: "800",
      screen_resolution: "360x800", viewport_height: "656", viewport_width: "360", viewport_size: "360x656",
      color_depth: "24", pixel_ratio: "2", current_url: `${BASE}/`, pathname: "/", search: "", hash: "",
      host: "chat.z.ai", hostname: "chat.z.ai", protocol: "https:", referrer: "", title: "Z.ai",
      timezone_offset: "-360", is_mobile: "true", is_touch: "true", max_touch_points: "2",
      browser_name: "Chrome", os_name: "Android", signature_timestamp: String(ts),
    };
  }

  function _pad(n) { return String(n).padStart(2, "0"); }
  function buildBody(model, messages, prompt, opts) {
    const d = new Date();
    const date = `${d.getFullYear()}-${_pad(d.getMonth() + 1)}-${_pad(d.getDate())}`;
    const tm = `${_pad(d.getHours())}:${_pad(d.getMinutes())}:${_pad(d.getSeconds())}`;
    const now = `${date} ${tm}`;
    const features = {
      image_generation: false,
      // NOT the search toggle — chat.z.ai's UI hardcodes web_search:false and
      // drives search via auto_web_search + the advanced-search MCP server.
      web_search: false, auto_web_search: !!opts.webSearch, preview_mode: true,
      flags: [], vlm_tools_enable: false, vlm_web_search_enable: false, vlm_website_mode: false,
      enable_thinking: !!opts.enableThinking,
    };
    if (opts.enableThinking && opts.reasoningEffort) features.reasoning_effort = opts.reasoningEffort;
    const body = {
      stream: true, model, messages, signature_prompt: prompt, params: opts.params || {}, extra: {}, features,
      variables: {
        "{{USER_NAME}}": "User", "{{USER_LOCATION}}": "Unknown", "{{CURRENT_DATETIME}}": now,
        "{{CURRENT_DATE}}": date, "{{CURRENT_TIME}}": tm,
        "{{CURRENT_WEEKDAY}}": d.toLocaleDateString("en-US", { weekday: "long" }),
        "{{CURRENT_TIMEZONE}}": "Asia/Dhaka", "{{USER_LANGUAGE}}": "en-US",
      },
      chat_id: uuid(), id: uuid(),
      background_tasks: { title_generation: false, tags_generation: false },
    };
    // Top-level (not inside features), mirroring the UI's search toggle. An
    // explicit mcpServers selection (deep-web-search) REPLACES the default —
    // the UI never stacks the two.
    if (opts.mcpServers) body.mcp_servers = opts.mcpServers.slice();
    else if (opts.webSearch) body.mcp_servers = ["advanced-search"];
    if (opts.captchaParam) body.captcha_verify_param = opts.captchaParam;
    return body;
  }

  // patch one shared text buffer (port of translate.py patch logic)
  function patch(cur, inner) {
    if (inner.edit_content != null) return cur.slice(0, inner.edit_index || 0) + String(inner.edit_content);
    if (inner.content != null) return String(inner.content);
    if (inner.delta_content) return cur + String(inner.delta_content);
    return cur;
  }

  // serialize captcha mints — they share fixed DOM element ids, so concurrent
  // mints would clash. fetches after the mint can still overlap.
  let _capLock = Promise.resolve();
  function mintCaptchaSerialized(timeoutMs) {
    const run = _capLock.then(() => mintCaptcha(timeoutMs), () => mintCaptcha(timeoutMs));
    _capLock = run.then(() => {}, () => {});
    return run;
  }

  // ── low-level: one signed request → RAW upstream `data` objects ──────────────
  // Yields each inner chat:completion `data` dict verbatim. Throws
  // GLMCaptchaRejected/GLMError ONLY before the first yield; once content has
  // streamed, late error events are swallowed (preserves no-dup-output).
  async function* _request({ token, model, messages, enableThinking, reasoningEffort, params, captchaParam, webSearch, mcpServers }) {
    messages = foldSystem(messages);
    const prompt = lastUserText(messages);
    const uid = userIdOf(token);
    const ts = Date.now();
    const requestId = uuid();
    const sig = await signRequest(prompt, requestId, uid, ts);
    const qs = new URLSearchParams(buildQuery(token, uid, ts, requestId)).toString();
    const body = buildBody(model, messages, prompt, { enableThinking, reasoningEffort, params, captchaParam, webSearch, mcpServers });

    const resp = await fetch(`${BASE}/api/v2/chat/completions?${qs}`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        Accept: "*/*",
        "X-FE-Version": FE_VERSION,
        "X-Region": X_REGION,
        "X-Signature": sig,
      },
      body: JSON.stringify(body),
    });
    if (resp.status === 401) throw new GLMError("unauthorized (token expired/invalid)", 401);
    // HTML on the completion endpoint = the per-IP block page, whatever the
    // status says. Detect it before the generic error path so it stays
    // recognisable (kind:"blocked") end-to-end.
    const ctype = (resp.headers.get("content-type") || "").toLowerCase();
    if (resp.status >= 400 || ctype.indexOf("text/html") >= 0) {
      const text = (await resp.text()).trim();
      const looksHtml = ctype.indexOf("text/html") >= 0 ||
        /^<!doctype html/i.test(text) || /^<html/i.test(text);
      if (looksHtml) throw new GLMBlocked("chat.z.ai returned an HTML block page (IP rate-limited)", resp.status);
      throw new GLMError(text || `upstream HTTP ${resp.status}`, resp.status);
    }

    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let yielded = false, buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx); buf = buf.slice(idx + 2);
        for (const line of frame.split("\n")) {
          if (!line.startsWith("data:")) continue;
          const p = line.slice(5).trim();
          if (!p || p === "[DONE]") continue;
          let obj; try { obj = JSON.parse(p); } catch (e) { continue; }
          if (!obj || obj.type !== "chat:completion") continue;
          const data = obj.data || {};
          const err = data.error;
          if (err) {
            if (!yielded) {
              const code = err.code || err.error_code;
              const detail = err.detail || err;
              if (code === "FRONTEND_CAPTCHA_REQUIRED" || code === "CAPTCHA_VERIFICATION_FAILED")
                throw new GLMCaptchaRejected(detail, code);
              throw new GLMError(detail, code);
            }
            continue; // spurious post-completion error
          }
          yielded = true;
          yield data;
        }
      }
    }
  }

  // turn raw `data` objects into {phase, delta, text, done} for UIs
  async function* _process(rawIter) {
    let answer = "", reasoning = "";
    for await (const data of rawIter) {
      const thinking = data.phase === "thinking";
      const prev = thinking ? reasoning : answer;
      const next = patch(prev, data);
      const delta = next.startsWith(prev) ? next.slice(prev.length) : next;
      if (thinking) reasoning = next; else answer = next;
      if (delta) yield { phase: thinking ? "thinking" : "answer", delta, text: next, done: !!data.done };
    }
  }

  // ── RAW single-attempt stream (worker → server-translator path) ───────────────
  // One captcha mint + one request. Throws on pre-content errors so the SERVER's
  // rotation/captcha-retry logic decides what to do next.
  async function* streamRaw(opts) {
    const o = Object.assign({ model: "glm-4.7", enableThinking: false, reasoningEffort: null, params: {}, webSearch: false }, opts);
    if (!o.token) o.token = await mintGuestToken();
    const captchaParam = await mintCaptchaSerialized();
    yield* _request(Object.assign({}, o, { captchaParam }));
  }

  // ── public streaming API (mints captcha + 1 retry on captcha rejection) ───────
  async function* streamCompletion(opts) {
    const o = Object.assign({ model: "glm-4.7", enableThinking: false, reasoningEffort: null, params: {}, webSearch: false }, opts);
    if (!o.token) o.token = await mintGuestToken();
    let attempts = 0;
    while (true) {
      const captchaParam = await mintCaptchaSerialized();
      let started = false;
      try {
        for await (const ev of _process(_request(Object.assign({}, o, { captchaParam })))) {
          started = true;
          yield ev;
        }
        return;
      } catch (e) {
        if (e instanceof GLMCaptchaRejected && !started && attempts < 2) { attempts++; continue; }
        throw e;
      }
    }
  }

  // ── convenience: prompt-in, full-text-out, streaming via onDelta ──────────────
  async function complete(opts) {
    const o = Object.assign({}, opts);
    if (!o.messages) o.messages = [{ role: "user", content: o.prompt || "" }];
    let full = "";
    for await (const ev of streamCompletion(o)) {
      if (ev.phase === "answer") { full += ev.delta; if (o.onDelta) o.onDelta(ev.delta, ev); }
      else if (o.onThinking) o.onThinking(ev.delta, ev);
    }
    return full;
  }

  const GLM = {
    BASE, FE_VERSION,
    mintGuestToken, mintCaptcha, mintCaptchaSerialized, signRequest,
    streamCompletion, streamRaw, complete,
    GLMError, GLMCaptchaRejected, GLMBlocked,
    _internals: { signRequest, buildBody, buildQuery, foldSystem, userIdOf, b64utf8 },
  };

  if (typeof module !== "undefined" && module.exports) module.exports = GLM;
  root.GLM = GLM;
})(typeof window !== "undefined" ? window : this);
