"""The dashboard must tell the truth about which IP is serving traffic.

A backgrounded worker tab can hold its WebSocket open while being unable to run
JS. The hub stops routing to it (see ``worker.Worker.alive``), so the dashboard
must NOT keep claiming "upstream uses your browser IP" — otherwise the operator
has no idea their residential-IP egress silently stopped.

Covers all four payload shapes: no worker, live, socket-open-but-frozen, and a
legacy status payload with no ``live`` field.

Run: PYTHONPATH=. .venv/bin/python tests/test_worker_states.py
"""
import asyncio, json, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from glm2api import admin
from playwright.async_api import async_playwright

DASH = admin._dashboard_html()
WORKER = {"connected": 0, "served": 0, "busy": 0, "live": 0}
BASE = {"ok": True, "auth_required": False, "pool": {"active": 1, "total": 1, "dead": 0},
        "login_state": {"active": False, "stage": ""}, "login_captcha_mode": "auto",
        "novnc_url": "", "api_base": "/v1", "accounts": []}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _s(self, b, ct="application/json"):
        b = b.encode() if isinstance(b, str) else b
        self.send_response(200); self.send_header("content-type", ct)
        self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if "/api/status" in self.path:
            return self._s(json.dumps({**BASE, "worker": WORKER}))
        if self.path in ("/", "/admin"): return self._s(DASH, "text/html")
        if self.path.startswith("/v1/models"): return self._s(json.dumps({"data": [{"id": "glm-5.2"}]}))
        return self._s(json.dumps({"ok": True}))

srv = HTTPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

async def main():
    global WORKER
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        pg = await b.new_page()
        errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
        await pg.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")

        async def state():
            await pg.wait_for_timeout(2900)   # status polls every 2.5s
            return (await pg.text_content('#wk-status')).strip(), (await pg.text_content('#wk-n')).strip()

        # 1. no worker at all
        s, n = await state()
        assert 'server' in s.lower() and 'no worker' in s.lower(), s
        assert n == 'off', n
        print("no worker      :", n, "|", s[:70])

        # 2. live worker
        WORKER = {"connected": 1, "served": 4, "busy": 0, "live": 1}
        s, n = await state()
        assert 'connected' in s.lower() and 'your' in s.lower(), s
        assert n == '1 on', n
        print("live worker    :", n, "|", s[:70])

        # 3. socket open but tab frozen — must NOT claim the browser IP is in use
        WORKER = {"connected": 1, "served": 4, "busy": 0, "live": 0}
        s, n = await state()
        assert 'not responding' in s.lower(), s
        assert 'server' in s.lower(), "frozen state must say traffic uses the server IP"
        assert n == 'off', f"wk-n={n} should read off when no LIVE worker"
        print("frozen worker  :", n, "|", s[:90])

        # 4. old server without the 'live' field -> fall back to connected
        WORKER = {"connected": 2, "served": 9, "busy": 0}
        s, n = await state()
        assert 'connected' in s.lower(), s
        assert n == '2 on', n
        print("legacy payload :", n, "|", s[:70])

        await b.close(); srv.shutdown()
        if errs: print("PAGE ERRORS:", errs); raise SystemExit(1)
        print("\nworker states: OK")

asyncio.run(main())
