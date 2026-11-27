"""Prove the userscript's virtual OpenAI endpoint works browser-native.

On a FOREIGN origin we load glm-client.js + glm-openai.user.js, then make an
OpenAI-style streaming POST to the sentinel URL (https://glm.userjs/v1/chat/
completions). The userscript must intercept it, run GLM in-page, and stream back
proper OpenAI `chat.completion.chunk` deltas — no server involved.

Requires network. Run: PYTHONPATH=. .venv/bin/python tests/test_userscript_endpoint.py
"""
import asyncio, pathlib, sys
from playwright.async_api import async_playwright

ROOT = pathlib.Path(__file__).parent.parent / "browser"
CLIENT_JS = (ROOT / "glm-client.js").read_text()
USER_JS = (ROOT / "glm-openai.user.js").read_text()
ORIGIN = "https://example.com"

PAGE = """<!doctype html><meta charset=utf-8><title>userjs test</title><body><pre id=o></pre>
<script src="/glm-client.js"></script>
<script src="/glm-openai.user.js"></script>
<script>
(async () => {
  try {
    window.__STATUS = 'running';
    const r = await fetch('https://glm.userjs/v1/chat/completions', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'authorization': 'Bearer testkey' },
      body: JSON.stringify({ model: 'glm-4.7', stream: true,
        messages: [{ role: 'user', content: 'Reply with exactly one word: ping' }] }),
    });
    if (!r.body) throw new Error('no response body');
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = '', content = '', sawRole = false, sawDone = false;
    while (true) {
      const { done, value } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf('\\n\\n')) >= 0) {
        const frame = buf.slice(0, i); buf = buf.slice(i + 2);
        for (const ln of frame.split('\\n')) {
          if (!ln.startsWith('data:')) continue;
          const p = ln.slice(5).trim();
          if (p === '[DONE]') { sawDone = true; continue; }
          if (!p) continue;
          const o = JSON.parse(p);
          document.getElementById('o').textContent += JSON.stringify(o.choices && o.choices[0]) + '\\n';
          const dl = o.choices && o.choices[0] && o.choices[0].delta || {};
          if (dl.role) sawRole = true;
          if (dl.content) content += dl.content;
        }
      }
    }
    window.__RESULT = { content, sawRole, sawDone, object: 'chat.completion.chunk' };
    window.__STATUS = 'done';
  } catch (e) { window.__ERR = String(e && e.stack || e); window.__STATUS = 'error'; }
})();
</script></body>"""


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await b.new_context(user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"))
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))

        async def handler(route):
            u = route.request.url.split("?")[0]
            if u in (ORIGIN + "/", ORIGIN):
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=PAGE)
            elif u == ORIGIN + "/glm-client.js":
                await route.fulfill(status=200, content_type="application/javascript", body=CLIENT_JS)
            elif u == ORIGIN + "/glm-openai.user.js":
                await route.fulfill(status=200, content_type="application/javascript", body=USER_JS)
            else:
                await route.continue_()
        await ctx.route(ORIGIN + "/**", handler)

        await page.goto(ORIGIN + "/", wait_until="domcontentloaded")
        status = None
        for _ in range(120):
            status = await page.evaluate("() => window.__STATUS")
            if status in ("done", "error"):
                break
            await asyncio.sleep(0.5)
        res = await page.evaluate("() => window.__RESULT")
        err = await page.evaluate("() => window.__ERR")
        await b.close()

        print("status :", status)
        print("result :", res)
        if status != "done":
            print("error  :", err)
        if errs:
            print("PAGE ERRORS:", errs)

        ok = (status == "done" and res and res.get("content", "").strip()
              and res.get("sawRole") and res.get("sawDone"))
        print("\n" + ("✅ USERSCRIPT VIRTUAL OPENAI ENDPOINT WORKS (browser-native, OpenAI SSE shape)"
                      if ok else "❌ FAILED"))
        sys.exit(0 if ok else 1)


asyncio.run(main())
