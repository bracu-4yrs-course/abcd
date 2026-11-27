"""End-to-end proof for Option 2: glm-client.js runs a full GLM completion
entirely in the browser, served from a FOREIGN origin (https://example.com) —
no server proxy. Token mint + Aliyun captcha mint + signature + completion fetch
+ SSE parse all happen client-side, from the browser's own IP.

Requires network (chat.z.ai, o.alicdn.com, the Aliyun captcha gateway).
Run: PYTHONPATH=. .venv/bin/python tests/test_browser_native.py
"""
import asyncio, pathlib, sys
from playwright.async_api import async_playwright

CLIENT_JS = (pathlib.Path(__file__).parent.parent / "browser" / "glm-client.js").read_text()

DEMO_HTML = """<!doctype html><html><head><meta charset=utf-8><title>glm browser-native test</title></head>
<body><h1>glm-client.js — foreign-origin test</h1><pre id=out></pre>
<script src="/glm-client.js"></script>
<script>
(async () => {
  const out = document.getElementById('out');
  try {
    window.__STATUS = 'running';
    const text = await GLM.complete({
      prompt: 'Reply with exactly one word: hello',
      onDelta: (d) => { window.__PARTIAL = (window.__PARTIAL || '') + d; out.textContent = window.__PARTIAL; }
    });
    window.__RESULT = text;
    window.__STATUS = 'done';
  } catch (e) {
    window.__ERR = String((e && e.stack) || e);
    window.__STATUS = 'error';
  }
})();
</script></body></html>"""

ORIGIN = "https://example.com"


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-blink-features=AutomationControlled"])
        ctx = await b.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
            locale="en-US",
        )
        page = await ctx.new_page()
        page_errors = []
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("console", lambda m: print("  [console]", m.type, m.text) if m.type in ("error", "warning") else None)

        # Serve the demo page + client JS on the FOREIGN origin; everything else passes through.
        async def handler(route):
            url = route.request.url.split("?")[0]
            if url in (ORIGIN + "/", ORIGIN):
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=DEMO_HTML)
            elif url == ORIGIN + "/glm-client.js":
                await route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body=CLIENT_JS)
            else:
                await route.continue_()
        await ctx.route(ORIGIN + "/**", handler)

        print(f"loading {ORIGIN}/ (document origin will be {ORIGIN}) …")
        await page.goto(ORIGIN + "/", wait_until="domcontentloaded")

        # wait up to 60s for the completion to finish
        status = None
        for _ in range(120):
            status = await page.evaluate("() => window.__STATUS")
            if status in ("done", "error"):
                break
            await asyncio.sleep(0.5)

        result = await page.evaluate("() => window.__RESULT")
        err = await page.evaluate("() => window.__ERR")
        origin = await page.evaluate("() => location.origin")
        await b.close()

        print(f"\ndocument origin : {origin}")
        print(f"status          : {status}")
        if status == "done":
            print(f"answer          : {result!r}")
        else:
            print(f"error           : {err}")

        if page_errors:
            print("PAGE ERRORS:", page_errors)

        ok = status == "done" and bool(result and result.strip())
        print("\n" + ("✅ BROWSER-NATIVE GLM CALL WORKS FROM A FOREIGN ORIGIN — option 2 proven"
                      if ok else "❌ FAILED"))
        sys.exit(0 if ok else 1)


asyncio.run(main())
