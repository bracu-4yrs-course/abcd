// ==UserScript==
// @name         GLM browser-native OpenAI endpoint
// @namespace    glm2api
// @version      0.1.0
// @description  Serve GLM (chat.z.ai) as a virtual OpenAI endpoint, called from YOUR browser IP. Point any browser-side OpenAI client (JanitorAI custom proxy, etc.) at the sentinel URL below — no server, no proxy, no IP block.
// @author       glm2api
// @match        https://janitorai.com/*
// @match        https://*.janitorai.com/*
// @match        https://*.hf.space/*
// @run-at       document-start
// @grant        none
// @require      https://raw.githubusercontent.com/Sexlovr/glm2api/feat/account-rotation-and-dashboard/browser/glm-client.js
// ==/UserScript==
//
// ── HOW TO USE ───────────────────────────────────────────────────────────────
// 1. Install Tampermonkey, then install this script.
// 2. In your OpenAI client (e.g. JanitorAI → "Proxy" → custom OpenAI config), set:
//        Base URL / Reverse-proxy URL :  https://glm.userjs/v1
//        API key                      :  anything (ignored), or your account JWT
//                                          to unlock glm-5.2 etc. (see TOKEN below)
//        Model                        :  glm-4.7   (guest)  /  glm-5.2 (needs token)
// 3. Chat. The completion is signed + captcha-solved + fetched by THIS browser,
//    so chat.z.ai sees your residential IP.
//
// ── NOTES ────────────────────────────────────────────────────────────────────
// • The sentinel host (https://glm.userjs) is fake — fetches to it never hit the
//   network; we intercept them. Change SENTINEL below if it clashes.
// • TOKEN: a guest token (auto) reaches glm-4.7 only. For glm-5.2 / GLM-5.1, put
//   a chat.z.ai account JWT in the client's API-key field (we read "Bearer <jwt>").
// • CSP: if the target site has a strict Content-Security-Policy that blocks
//   loading o.alicdn.com (the Aliyun captcha SDK) or connecting to chat.z.ai, the
//   in-page mint will fail. JanitorAI currently allows it; if a site doesn't, use
//   the iframe-bridge variant (ask the glm2api author) or run on your own hub page.

(function () {
  "use strict";

  const SENTINEL = "https://glm.userjs"; // fake base; set your client's proxy URL to SENTINEL + "/v1"
  const PREFIX = SENTINEL + "/v1";

  function waitForGLM() {
    return new Promise((res) => {
      (function poll() { if (window.GLM) res(window.GLM); else setTimeout(poll, 30); })();
    });
  }

  function sse(obj) { return "data: " + JSON.stringify(obj) + "\n\n"; }
  function chunk(id, created, model, delta, finish) {
    return { id, object: "chat.completion.chunk", created, model,
             choices: [{ index: 0, delta, finish_reason: finish || null }] };
  }

  async function handleCompletions(reqBody, authToken) {
    const GLM = await waitForGLM();
    const body = JSON.parse(reqBody || "{}");
    const model = body.model || "glm-4.7";
    const id = "chatcmpl-" + (crypto.randomUUID ? crypto.randomUUID() : Date.now());
    const created = Math.floor(Date.now() / 1000);
    const wantStream = body.stream !== false;
    // account JWT can arrive via the Authorization header (Bearer <jwt>); ignore short keys
    const token = (authToken && authToken.split(".").length === 3) ? authToken : undefined;

    const opts = {
      model, token,
      messages: body.messages || [],
      enableThinking: body.enable_thinking != null ? !!body.enable_thinking : false,
      reasoningEffort: body.reasoning_effort || null,
      params: {},
    };

    if (wantStream) {
      const stream = new ReadableStream({
        async start(ctrl) {
          const enc = new TextEncoder();
          try {
            ctrl.enqueue(enc.encode(sse(chunk(id, created, model, { role: "assistant", content: "" }, null))));
            for await (const ev of GLM.streamCompletion(opts)) {
              if (ev.phase === "answer" && ev.delta)
                ctrl.enqueue(enc.encode(sse(chunk(id, created, model, { content: ev.delta }, null))));
              // reasoning tokens (ev.phase==="thinking") are dropped for OpenAI shape; expose if your client supports it
            }
            ctrl.enqueue(enc.encode(sse(chunk(id, created, model, {}, "stop"))));
            ctrl.enqueue(enc.encode("data: [DONE]\n\n"));
          } catch (e) {
            ctrl.enqueue(enc.encode(sse({ error: { message: String(e && e.message || e), type: "glm_error" } })));
          }
          ctrl.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
    }

    // non-streaming: aggregate
    let full = "";
    try {
      full = await GLM.complete(opts);
    } catch (e) {
      return new Response(JSON.stringify({ error: { message: String(e && e.message || e) } }),
        { status: 502, headers: { "Content-Type": "application/json" } });
    }
    return new Response(JSON.stringify({
      id, object: "chat.completion", created, model,
      choices: [{ index: 0, message: { role: "assistant", content: full }, finish_reason: "stop" }],
      usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  }

  function modelsResponse() {
    const ids = ["glm-4.7", "glm-5.2", "GLM-5.1", "GLM-5-Turbo", "0727-360B-API"];
    return new Response(JSON.stringify({
      object: "list",
      data: ids.map((i) => ({ id: i, object: "model", created: 0, owned_by: "z.ai" })),
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  }

  // ── intercept fetch ────────────────────────────────────────────────────────
  const origFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const url = typeof input === "string" ? input : (input && input.url) || "";
    if (url.startsWith(PREFIX)) {
      const path = url.slice(PREFIX.length).split("?")[0];
      const headers = new Headers((init && init.headers) || (input && input.headers) || {});
      const auth = (headers.get("authorization") || "").replace(/^Bearer\s+/i, "").trim();
      if (path === "/chat/completions") {
        let bodyText = (init && init.body) || (typeof input !== "string" && input.body) || "{}";
        if (bodyText instanceof Blob) bodyText = await bodyText.text();
        if (typeof bodyText !== "string") { try { bodyText = JSON.stringify(bodyText); } catch (e) { bodyText = "{}"; } }
        return handleCompletions(bodyText, auth);
      }
      if (path === "/models") return modelsResponse();
      return new Response(JSON.stringify({ error: { message: "glm-userjs: unknown path " + path } }),
        { status: 404, headers: { "Content-Type": "application/json" } });
    }
    return origFetch(input, init);
  };

  console.log("[glm-openai.user.js] active — point your OpenAI client at " + PREFIX);
})();
