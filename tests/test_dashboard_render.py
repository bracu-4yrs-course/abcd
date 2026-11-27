import asyncio, json, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from glm2api import admin
from playwright.async_api import async_playwright

DASH = admin._dashboard_html()

STATUS = {"ok": True, "auth_required": False, "pool": {"active": 3, "total": 5, "dead": 1},
          "login_state": {"active": False, "stage": ""}, "login_captcha_mode": "auto",
          "novnc_url": "", "api_base": "/v1", "worker": {"connected": 0, "served": 0, "busy": 0},
          "accounts": [
              {"id": 1, "email": "a@edu.pl", "status": "active", "note": "", "has_token": True, "last_used": None, "fail_count": 0},
              {"id": 2, "email": "b@edu.pl", "status": "dead", "note": "flagged", "has_token": False, "last_used": None, "fail_count": 3}]}
# Mirrors what /v1/models really returns now: base ids PLUS every advertised
# suffix variant. The dashboard must collapse these back onto 5 distinct models.
MODELS = {"data": [{"id": i} for i in [
    "glm-5.2", "glm-5.2-nothink", "glm-5.2-high", "glm-5.2-max",
    "glm-5.2-search", "glm-5.2-high-search", "glm-5.2-max-search",
    "GLM-5.1", "GLM-5.1-nothink", "GLM-5.1-search", "GLM-5.1-nothink-search",
    "glm-4.7", "glm-4.7-nothink", "glm-4.7-search", "glm-4.7-nothink-search",
    "0727-360B-API",
    "glm-4.6v",
]]}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, body, ct="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(200); self.send_header("content-type", ct)
        self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/" or self.path.startswith("/admin"):
            if "/api/status" in self.path: return self._send(json.dumps(STATUS))
            if self.path in ("/", "/admin"): return self._send(DASH, "text/html")
            if "/api/proxy" in self.path: return self._send(json.dumps({"ok": True, "enabled": False, "count": 0, "raw": ""}))
            if "/screenshot" in self.path: return self._send(b"", "image/jpeg")
            return self._send(json.dumps({"ok": True}))
        if self.path.startswith("/v1/models"): return self._send(json.dumps(MODELS))
        return self._send(json.dumps({"ok": True}))
    def do_POST(self):
        try:
            n = int(self.headers.get("content-length", 0)); self.rfile.read(n)
        except Exception: pass
        return self._send(json.dumps({"ok": True}))

srv = HTTPServer(("127.0.0.1", 0), H)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True)
        pg = await b.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        await pg.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
        await pg.wait_for_timeout(500)

        s_active = await pg.text_content('#s-active')
        s_models = await pg.text_content('#s-models')
        acct = await pg.inner_html('#acct-list')
        print("stats active/total/dead/models:", s_active,
              await pg.text_content('#s-total'), await pg.text_content('#s-dead'), s_models)
        assert s_active == '3', f"s-active={s_active}"
        # 17 advertised ids collapse to 5 distinct models — the stat must not
        # count suffix variants as separate models.
        assert s_models == '5', f"s-models={s_models} (variants counted as models?)"
        assert 'a@edu.pl' in acct and 'b-dead' in acct, "accounts not rendered"

        for t in ['accounts', 'models', 'proxies', 'docs', 'overview']:
            await pg.click(f'.tab[data-t={t}]'); await pg.wait_for_timeout(120)
            assert await pg.get_attribute(f'#t-{t}', 'hidden') is None, f"{t} hidden after click"

        # Accounts tab: browser-login controls must be present + captcha mode shown
        await pg.click('.tab[data-t=accounts]'); await pg.wait_for_timeout(150)
        for sel in ['#a-email', '#a-pass', '#a-btn', '#a-token', '#acct-list',
                    '#login-card', '#shot', '#slidebar', '#manbtn']:
            assert await pg.query_selector(sel) is not None, f"missing browser-login control {sel}"
        cap = await pg.text_content('#cap-mode')
        assert 'auto' in cap, f"cap-mode not shown: {cap!r}"
        # per-account Login button (starts the headless browser) must render
        acct2 = await pg.inner_html('#acct-list')
        assert 'doLogin(' in acct2 and 'Login' in acct2, "per-account Login button missing"
        print("accounts/browser-login tab ok · cap-mode:", cap.strip())

        await pg.click('.tab[data-t=models]'); await pg.wait_for_timeout(200)
        mbody = await pg.inner_html('#m-body')
        assert 'GLM 5' in mbody and 'GLM 4' in mbody, "family groups missing"
        assert 'ab-free' in mbody and 'ab-acct' in mbody, "tier badges missing"
        assert await pg.text_content('#m-count') == '5', \
            f"m-count={await pg.text_content('#m-count')} — variants not collapsed"
        # one card per distinct model, not one per advertised id
        cards = await pg.query_selector_all('.mcard')
        assert len(cards) == 5, f"{len(cards)} model cards for 5 models"
        # variants render as tappable chips carrying the FULL suffixed id
        chips = await pg.query_selector_all('.vchip')
        assert len(chips) >= 12, f"only {len(chips)} variant chips"
        chip_ids = [await c.get_attribute('data-m') for c in chips]
        for want in ('glm-5.2-max', 'glm-5.2-max-search', 'GLM-5.1-nothink', 'glm-4.7-search'):
            assert want in chip_ids, f"chip for {want} missing"
        assert 'glm-5.2' not in [c for c in chip_ids], "bare id must not be a variant chip"
        print(f"models: 5 cards + {len(chips)} variant chips, groups+badges ok")

        await pg.fill('#m-search', '4.7'); await pg.wait_for_timeout(150)
        mbody2 = await pg.inner_html('#m-body')
        assert 'glm-4.7' in mbody2 and 'glm-5.2' not in mbody2, "search filter broken"
        # searching a suffix must surface the models that support it
        await pg.fill('#m-search', 'max'); await pg.wait_for_timeout(150)
        mbody3 = await pg.inner_html('#m-body')
        assert 'glm-5.2' in mbody3, "suffix search found no model"
        assert 'glm-4.7' not in mbody3, "suffix search matched a model lacking it"
        await pg.fill('#m-search', ''); await pg.wait_for_timeout(150)
        print("search filter ok (base ids + suffixes)")

        # connect card: key note reflects auth_required:false
        await pg.click('.tab[data-t=overview]'); await pg.wait_for_timeout(100)
        kn = await pg.text_content('#key-note')
        assert 'not enforced' in kn, f"key-note={kn}"
        print("connect card key-note ok:", kn.strip())

        # browser-worker card present + status reflects "no worker"
        assert await pg.query_selector('#wk-status') is not None, "worker card missing"
        wks = await pg.text_content('#wk-status')
        assert 'server' in wks.lower(), f"wk-status={wks!r}"
        print("browser-worker card ok:", wks.strip())

        await b.close()
        srv.shutdown()
        if errors:
            print("PAGE ERRORS:", errors); raise SystemExit(1)
        print("\nNO JS ERRORS — DASHBOARD FULLY FUNCTIONAL")

asyncio.run(main())
