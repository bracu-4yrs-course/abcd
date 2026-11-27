"""
captcha_worker.py
=================

Browser worker that mints a fresh, valid ``captcha_verify_param`` for
chat.z.ai's mandatory Aliyun TRACELESS captcha (3.0, SceneId ``didk33e0``).

How it works
------------
chat.z.ai loads Aliyun's AliyunCaptcha.js and calls ``window.initAliyunCaptcha``
with ``MODE=popup``, ``region="sgp"``, ``prefix="no8xfe"``. For the 3.0
``TRACELESS`` scene the SDK auto-completes (no slider / no human) and invokes the
``success`` callback with the GLM-facing param, which is exactly::

    base64( JSON.stringify({certifyId, sceneId, isSign:true}) )

(confirmed in AliyunCaptcha.js:
 ``"3.0"===e.verifyType && e.success(window.btoa(M()({certifyId:u.CertifyId,sceneId:e.SceneId,isSign:!0})))``)

Two mint modes (``CAPTCHA_MINT_MODE``, default ``realpage``):

* **realpage** — mint on the REAL chat.z.ai page in a FRESH browser context per
  mint. Measured 2026-08: Aliyun's traceless scoring rejects every synthetic
  page (the old harness F001s from any IP, headless or headed), but a fresh
  context loading the real page passes on the first mint with high reliability
  (9/9 across trials), INCLUDING back-to-back (~10s per mint — one browser
  process stays warm, each mint gets virgin cookies/storage). A failure cools
  the minter down for a few minutes so we don't hammer the IP into a poisoned
  risk score. Params are single-use; captcha is required for EVERY completion,
  guest or registered (verified live).
* **harness** — the original synthetic page served on the real origin via
  request interception. Kept for reference/fallback; it no longer passes
  Aliyun's scoring as of 2026-08.

The browser runs HEADED by default in realpage mode (``CAPTCHA_HEADLESS=0``) —
on HF Spaces the container starts under Xvfb (see Dockerfile/start.sh) so
headed Chromium works without a display. All passing mints were headed.
"""

import asyncio
import base64
import json
import os
import time
from typing import Optional

from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Playwright

try:
    from playwright_stealth import Stealth  # optional — applied when present
except Exception:  # noqa: BLE001
    Stealth = None

# ---- chat.z.ai's exact Aliyun captcha config (extracted from the prod bundle) ----
SCENE_ID = "didk33e0"        # Sh.SCENE_ID when hostname === "chat.z.ai"
REGION = "sgp"               # Sh.REGION (Uj)
PREFIX = "no8xfe"            # Sh.PREFIX
MODE = "popup"               # Sh.MODE
LOGO_IMAGE = "https://z-cdn.chatglm.cn/z-ai/static/logo.svg"
ALIYUN_SDK_URL = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"

ORIGIN = "https://chat.z.ai"
HARNESS_URL = f"{ORIGIN}/__captcha_harness"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

MINT_MODE = os.getenv("CAPTCHA_MINT_MODE", "realpage")   # realpage | harness
# realpage mints pass headed; headless is unproven. The Space runs under Xvfb,
# so headed Chromium works there without a display.
DEFAULT_HEADLESS = os.getenv("CAPTCHA_HEADLESS", "0") == "1"

# After a failed realpage mint, refuse to mint again for this long — repeated
# failed certify attempts poison the IP's risk score for minutes.
MINT_FAIL_COOLDOWN = float(os.getenv("CAPTCHA_MINT_FAIL_COOLDOWN", "180"))

# Injected on the real page: load the SDK if the page hasn't, create hidden
# popup anchors (unique ids per mint), init the traceless scene and click the
# trigger. Resolves with the param string, or '' on any failure.
_MINT_PAGE_JS = """
(config) => new Promise((resolve) => {
    const done = (v) => resolve(v || '');
    (async () => {
        if (!window.initAliyunCaptcha) {
            await new Promise((res, rej) => {
                const s = document.createElement('script');
                s.src = config.sdk; s.onload = res;
                s.onerror = () => rej(new Error('sdk load failed'));
                document.head.appendChild(s);
            }).catch(() => done(''));
            if (!window.initAliyunCaptcha) return;
        }
        const uid = 'glm-' + Math.random().toString(36).slice(2, 8);
        const d = document.createElement('div');
        d.id = uid;
        d.style.cssText = 'position:absolute;left:-99999px;top:-99999px;width:0;height:0;overflow:hidden';
        document.body.appendChild(d);
        const b = document.createElement('button');
        b.id = uid + '-btn'; b.type = 'button';
        b.style.cssText = 'position:absolute;left:-99999px;top:-99999px;width:1px;height:1px;opacity:0';
        document.body.appendChild(b);
        window.AliyunCaptchaConfig = { region: config.region, prefix: config.prefix };
        try {
            window.initAliyunCaptcha({
                SceneId: config.sceneId, mode: config.mode,
                element: '#' + uid, button: '#' + uid + '-btn',
                language: 'en', timeout: 10000, delayBeforeSuccess: false,
                success: (p) => done(p),
                fail: () => done(''),
                onError: () => {},
                getInstance: () => {
                    const btn = document.getElementById(uid + '-btn');
                    if (btn) btn.click();
                },
            });
        } catch (e) { done(''); }
        setTimeout(() => done(''), 30000);
    })();
});
"""

# Minimal harness page served on the real origin. It mirrors the chat.z.ai
# wiring (ffe / lN in the prod bundle): a hidden element + hidden trigger button,
# AliyunCaptchaConfig{region,prefix}, then initAliyunCaptcha with the success
# callback storing the base64 param on window.__CVP.
_HARNESS_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>h</title></head>
<body>
<div id="chat-captcha-element"
     style="position:absolute;left:-99999px;top:-99999px;width:0;height:0;overflow:hidden;pointer-events:none;"></div>
<button id="chat-captcha-trigger" type="button" aria-hidden="true" tabindex="-1"
        style="position:absolute;left:-99999px;top:-99999px;width:1px;height:1px;opacity:0;"></button>
<script>
window.__CVP = null;          // last minted param
window.__CVP_ERR = null;      // last error reason
window.__CVP_SEQ = 0;         // bumps every success, lets mint() detect a fresh one
window.__CAPTCHA_READY = false;
window.__captchaInstance = null;

window.AliyunCaptchaConfig = { region: %REGION%, prefix: %PREFIX% };

function __loadSdk() {
  return new Promise(function (resolve, reject) {
    if (window.initAliyunCaptcha) { resolve(); return; }
    var s = document.createElement('script');
    s.src = %SDK_URL%;
    s.onload = function () { resolve(); };
    s.onerror = function () { reject(new Error('sdk load failed')); };
    document.head.appendChild(s);
  });
}

window.__initCaptcha = function () {
  return new Promise(function (resolve, reject) {
    __loadSdk().then(function () {
      if (!window.initAliyunCaptcha) { reject(new Error('initAliyunCaptcha missing')); return; }
      window.__CAPTCHA_READY = false;
      try {
        window.initAliyunCaptcha({
          SceneId: %SCENE_ID%,
          mode: %MODE%,
          element: '#chat-captcha-element',
          button: '#chat-captcha-trigger',
          captchaLogoImg: %LOGO%,
          language: 'en',
          timeout: 10000,
          delayBeforeSuccess: false,
          // 3.0 TRACELESS: SDK auto-completes and calls success() with the
          // base64 param base64(JSON({certifyId,sceneId,isSign:true})).
          success: function (param) {
            window.__CVP = param;
            window.__CVP_SEQ = (window.__CVP_SEQ | 0) + 1;
          },
          fail: function (e) {
            window.__CVP_ERR = 'fail:' + (typeof e === 'string' ? e : JSON.stringify(e || ''));
          },
          onError: function (e) {
            window.__CVP_ERR = 'onError:' + (typeof e === 'string' ? e : JSON.stringify(e || ''));
          },
          getInstance: function (instance) {
            window.__captchaInstance = instance;
            window.__CAPTCHA_READY = true;
            resolve();
          }
        });
      } catch (e) {
        reject(e);
      }
    }).catch(reject);
  });
};

// Trigger one fresh verification round.
//
// We deliberately RE-INITIALIZE the SDK (a fresh initAliyunCaptcha) on every
// round rather than calling instance.refresh(): refresh() pushes the SDK into a
// PUZZLE/upload fallback path that carries a ~27s internal delay before it
// auto-resolves, whereas a fresh init re-runs the fast TRACELESS handshake
// (~0.5s warm). Resets state, re-inits, then clicks the hidden trigger button.
window.__trigger = async function () {
  window.__CVP = null;
  window.__CVP_ERR = null;
  await window.__initCaptcha();
  var btn = document.getElementById('chat-captcha-trigger');
  if (btn) btn.click();
  return true;
};
</script>
</body></html>
"""


def _render_harness() -> str:
    return (
        _HARNESS_HTML
        .replace("%REGION%", json.dumps(REGION))
        .replace("%PREFIX%", json.dumps(PREFIX))
        .replace("%SDK_URL%", json.dumps(ALIYUN_SDK_URL))
        .replace("%SCENE_ID%", json.dumps(SCENE_ID))
        .replace("%MODE%", json.dumps(MODE))
        .replace("%LOGO%", json.dumps(LOGO_IMAGE))
    )


class CaptchaError(RuntimeError):
    pass


class CaptchaWorker:
    """Persistent warm headless-chromium worker that mints captcha params.

    Usage::

        worker = CaptchaWorker()
        await worker.start()
        param = await worker.mint()
        ...
        await worker.stop()
    """

    def __init__(self, headless: Optional[bool] = None, mint_timeout: float = 40.0,
                 init_timeout: float = 30.0, proxy: Optional[dict] = None):
        self.headless = DEFAULT_HEADLESS if headless is None else headless
        self.mint_timeout = mint_timeout
        self.init_timeout = init_timeout
        self.proxy = proxy  # Playwright proxy dict or None (routes captcha mint via proxy)

        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._ctx: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._lock = asyncio.Lock()
        self._harness_html = _render_harness()
        self._started = False
        self._mint_cooldown_until = 0.0
        self._stealth_cm = None

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._started:
            return
        if Stealth is not None:
            # wraps the playwright starter so every context gets stealth evasions
            self._stealth_cm = Stealth().use_async(async_playwright())
            self._pw = await self._stealth_cm.__aenter__()
        else:
            self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self.headless,
            proxy=self.proxy,
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
            ],
        )
        if MINT_MODE != "realpage":
            await self._open_page()
        self._started = True

    async def _open_page(self) -> None:
        """(Re)create context + page and load the harness on the real origin."""
        if self._ctx is not None:
            try:
                await self._ctx.close()
            except Exception:
                pass
        self._ctx = await self._browser.new_context(
            user_agent=UA,
            locale="en-US",
            viewport={"width": 1280, "height": 800},
        )

        # Serve our harness HTML on the real chat.z.ai origin.
        async def _route_handler(route):
            if route.request.url.rstrip("/") == HARNESS_URL:
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=self._harness_html,
                )
            else:
                await route.continue_()

        # Only intercept the harness document; everything else passes through.
        await self._ctx.route(HARNESS_URL, _route_handler)

        self._page = await self._ctx.new_page()
        await self._page.goto(HARNESS_URL, wait_until="domcontentloaded",
                              timeout=int(self.init_timeout * 1000))
        await self._init_sdk()

    async def _init_sdk(self) -> None:
        """Load + initialize the Aliyun SDK on the warm page."""
        await self._page.evaluate(
            """async () => { await window.__initCaptcha(); }"""
        )
        # confirm ready
        await self._page.wait_for_function(
            "() => window.__CAPTCHA_READY === true",
            timeout=int(self.init_timeout * 1000),
        )

    # ------------------------------------------------------------------- minting
    async def mint(self) -> str:
        """Return a fresh, single-use base64 ``captcha_verify_param``.

        realpage mode: opens the real chat.z.ai in a FRESH context (the
        reliability keystone — see module docstring), mints once, closes it.
        Failure engages a cooldown instead of an immediate retry hammer.
        harness mode: re-triggers the SDK on the warm harness page, with one
        self-heal retry."""
        if not self._started:
            await self.start()

        async with self._lock:
            if MINT_MODE == "realpage":
                return await self._mint_realpage()
            try:
                return await self._mint_once()
            except CaptchaError:
                # self-heal: rebuild the page once and retry
                await self._recover()
                return await self._mint_once()

    async def _mint_realpage(self) -> str:
        if time.monotonic() < self._mint_cooldown_until:
            raise CaptchaError(
                f"realpage mint cooling down after a failure "
                f"({self._mint_cooldown_until - time.monotonic():.0f}s left)")
        ctx: Optional[BrowserContext] = None
        try:
            from glm2api.proxies import proxy_manager  # optional round-robin per mint

            proxy = proxy_manager.playwright_proxy() if not self.proxy else self.proxy
            ctx = await self._browser.new_context(
                locale="en-US",
                viewport={"width": 1280, "height": 800},
                proxy=proxy,
            )
            page = await ctx.new_page()
            await page.goto(ORIGIN, wait_until="domcontentloaded",
                            timeout=int(self.init_timeout * 1000))
            # settle + minimal human-ish motion (matches the measured-good trials)
            await asyncio.sleep(4)
            for i in range(3):
                await page.mouse.move(180 + i * 90, 240 + i * 60)
                await asyncio.sleep(0.8)
            param = await asyncio.wait_for(
                page.evaluate(_MINT_PAGE_JS,
                              {"sdk": ALIYUN_SDK_URL, "sceneId": SCENE_ID,
                               "region": REGION, "prefix": PREFIX, "mode": MODE}),
                timeout=self.mint_timeout + 15.0,
            )
            _validate_param(param)  # raises CaptchaError on bad shape
            return param
        except CaptchaError:
            self._mint_cooldown_until = time.monotonic() + MINT_FAIL_COOLDOWN
            raise
        except Exception as e:  # noqa: BLE001 — page/network issues
            self._mint_cooldown_until = time.monotonic() + MINT_FAIL_COOLDOWN
            raise CaptchaError(f"realpage mint failed: {e}") from e
        finally:
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass

    async def _mint_once(self) -> str:
        page = self._page
        assert page is not None

        # snapshot current success sequence so we can detect a *new* one
        prev_seq = await page.evaluate("() => window.__CVP_SEQ | 0")

        # fire a verification round (re-inits the SDK fresh, then triggers)
        await page.evaluate("async () => { await window.__trigger(); }")

        deadline = time.monotonic() + self.mint_timeout
        while time.monotonic() < deadline:
            state = await page.evaluate(
                """(prev) => ({
                    seq: window.__CVP_SEQ | 0,
                    cvp: window.__CVP,
                    err: window.__CVP_ERR,
                    isNew: (window.__CVP_SEQ | 0) > prev && !!window.__CVP
                })""",
                prev_seq,
            )
            if state["isNew"]:
                param = state["cvp"]
                _validate_param(param)
                return param
            if state["err"]:
                raise CaptchaError(f"captcha verification error: {state['err']}")
            await asyncio.sleep(0.15)

        # timed out; grab any error for the message
        err = await page.evaluate("() => window.__CVP_ERR")
        raise CaptchaError(f"mint timeout after {self.mint_timeout}s (last err={err!r})")

    async def _recover(self) -> None:
        """Rebuild context+page when the page is in a bad state."""
        try:
            await self._open_page()
        except Exception as e:
            raise CaptchaError(f"recovery failed: {e}") from e

    async def stop(self) -> None:
        for closer in (
            lambda: self._ctx and self._ctx.close(),
            lambda: self._browser and self._browser.close(),
            lambda: self._pw and self._pw.stop(),
            lambda: self._stealth_cm and self._stealth_cm.__aexit__(None, None, None),
        ):
            try:
                res = closer()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        self._started = False

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.stop()


def _validate_param(param: str) -> None:
    """Sanity-check that the param decodes to the expected JSON shape."""
    if not param or not isinstance(param, str):
        raise CaptchaError(f"empty/invalid param: {param!r}")
    try:
        decoded = json.loads(base64.b64decode(param).decode("utf-8"))
    except Exception as e:
        raise CaptchaError(f"param is not valid base64-JSON: {e}; raw={param!r}")
    if "certifyId" not in decoded or "sceneId" not in decoded:
        raise CaptchaError(f"param missing certifyId/sceneId: {decoded!r}")


def decode_param(param: str) -> dict:
    """Decode a captcha_verify_param to its JSON dict (for inspection)."""
    return json.loads(base64.b64decode(param).decode("utf-8"))


# ------------------------------------------------------------------- self-test
async def _selftest():
    print("[selftest] starting warm browser ...")
    t0 = time.monotonic()
    worker = CaptchaWorker(headless=True)
    await worker.start()
    print(f"[selftest] browser warm in {time.monotonic()-t0:.1f}s")

    t1 = time.monotonic()
    p1 = await worker.mint()
    dt1 = time.monotonic() - t1
    print(f"\n[selftest] PARAM #1 minted in {dt1:.2f}s")
    print("  base64:", p1[:80], "...")
    print("  decoded:", json.dumps(decode_param(p1)))

    t2 = time.monotonic()
    p2 = await worker.mint()
    dt2 = time.monotonic() - t2
    print(f"\n[selftest] PARAM #2 minted in {dt2:.2f}s (warm browser reused)")
    print("  base64:", p2[:80], "...")
    print("  decoded:", json.dumps(decode_param(p2)))

    print("\n[selftest] distinct params:", p1 != p2)
    await worker.stop()
    print("[selftest] done.")


if __name__ == "__main__":
    asyncio.run(_selftest())
