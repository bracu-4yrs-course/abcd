"""End-to-end proof of the browser-worker hub.

Boots the REAL proxy (CAPTCHA_PROVIDER=none, so the server has NO captcha egress of
its own), opens the /worker page in headless Chromium as the admin, then POSTs a
normal OpenAI /v1/chat/completions. The only way a completion can succeed is if the
browser tab fulfilled it (minted the captcha + called chat.z.ai from the browser's
IP) and streamed it back over the WebSocket — proving the worker hub end-to-end.

Requires network. Run: PYTHONPATH=. .venv/bin/python tests/test_worker_e2e.py
"""
import asyncio, json, os, pathlib, subprocess, sys, time
import httpx
from playwright.async_api import async_playwright

REPO = pathlib.Path(__file__).resolve().parent.parent
PORT = 8077
BASE = f"http://127.0.0.1:{PORT}"
DATA = "/tmp/glm_worker_e2e_data"


async def wait_health(client, secs=40):
    for _ in range(secs * 2):
        try:
            if (await client.get("/health")).status_code == 200:
                return True
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False


async def main():
    os.makedirs(DATA, exist_ok=True)
    for f in pathlib.Path(DATA).glob("*"):
        try: f.unlink()
        except Exception: pass

    env = {**os.environ, "HOST": "127.0.0.1", "PORT": str(PORT),
           "CAPTCHA_PROVIDER": "none", "DATA_DIR": DATA, "PYTHONPATH": str(REPO)}
    logf = open("/tmp/glm_worker_e2e.log", "w")
    proc = subprocess.Popen([sys.executable, "-m", "glm2api"], cwd=str(REPO), env=env,
                            stdout=logf, stderr=subprocess.STDOUT)
    ok = False
    try:
        async with httpx.AsyncClient(base_url=BASE, timeout=httpx.Timeout(120.0, connect=10.0)) as client:
            assert await wait_health(client), "server did not become healthy"
            # create admin password → session cookie
            r = await client.post("/admin/api/setup", json={"password": "testpass12"})
            assert r.status_code == 200, f"setup failed: {r.status_code} {r.text}"
            cookie = client.cookies.get("glm2api_session")
            assert cookie, "no session cookie issued"

            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True, args=["--no-sandbox"])
                ctx = await b.new_context()
                await ctx.add_cookies([{"name": "glm2api_session", "value": cookie,
                                        "domain": "127.0.0.1", "path": "/"}])
                page = await ctx.new_page()
                errs = []
                page.on("pageerror", lambda e: errs.append(str(e)))
                await page.goto(f"{BASE}/worker", wait_until="domcontentloaded")

                # wait until the worker tab has registered over the WS
                connected = False
                for _ in range(40):
                    s = (await client.get("/admin/api/status")).json()
                    if s.get("worker", {}).get("connected", 0) >= 1:
                        connected = True
                        break
                    await asyncio.sleep(0.5)
                assert connected, "worker tab never connected over the WebSocket"
                print("worker connected ✓ — server captcha provider is 'none', so any "
                      "completion MUST be fulfilled by the browser tab")

                # fire a normal OpenAI streaming completion at the proxy
                content = ""
                async with client.stream("POST", "/v1/chat/completions", json={
                    "model": "glm-4.7", "stream": True,
                    "messages": [{"role": "user", "content": "Reply with exactly one word: pong"}],
                }) as resp:
                    assert resp.status_code == 200, f"completion HTTP {resp.status_code}"
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        obj = json.loads(payload)
                        if "error" in obj:
                            raise AssertionError(f"completion error: {obj['error']}")
                        delta = (obj.get("choices") or [{}])[0].get("delta", {}).get("content")
                        if delta:
                            content += delta

                served = (await client.get("/admin/api/status")).json().get("worker", {}).get("served", 0)
                egress_ip = await page.text_content("#w-ip")
                await b.close()

                print(f"answer        : {content!r}")
                print(f"worker served : {served}")
                print(f"browser egress: {egress_ip}")
                if errs:
                    print("PAGE ERRORS:", errs)
                ok = bool(content.strip()) and served >= 1 and not errs
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()
        logf.close()

    print("\n" + ("✅ BROWSER-WORKER HUB WORKS — the proxy served a completion via the "
                  "open tab, from the browser's IP (server had no captcha egress)"
                  if ok else "❌ FAILED (see /tmp/glm_worker_e2e.log)"))
    sys.exit(0 if ok else 1)


asyncio.run(main())
