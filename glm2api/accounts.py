"""Account manager: DB-backed token pool + on-demand browser login.

dpsk-aligned: the login browser is **headless** and launched ONLY for the duration
of a login (then closed), so nothing browser-related runs at idle. The slide-captcha
is auto-solved (CV); if that fails, a lightweight **screenshot panel** (page.screenshot
+ forwarded mouse drags) lets a human solve it — no VNC, no Xvfb, no extra processes.
The JWT is captured from the /api/v1/auths/signin response (token never expires).
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from typing import Any, Optional

from . import db
from . import slider_solver as _ss
from .config import settings
from .proxies import proxy_manager
from .zai_client import jwt_payload

# A chat.z.ai JWT (three base64url segments). Matched anywhere inside a paste so the
# user can drop a raw token, the signin-response JSON, a localStorage value, or even a
# whole `Authorization: Bearer …` header / cURL and we still find it.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]+)?")


def add_account_from_blob(blob: str, note: str = "") -> dict[str, Any]:
    """Add an account from a pasted JWT (or signin-response JSON) — NO browser/captcha.

    The token from chat.z.ai's signin **response** never expires and is everything the
    proxy needs (it's sent as ``Authorization: Bearer`` and its ``id`` claim feeds the
    request signature). So a token grabbed by logging in once in your own browser works
    just as well as one captured by the headless login — and sidesteps the slider/captcha
    entirely. (The signin *request* cURL can't be replayed: its captcha_verify_param is
    single-use and IP-bound.)
    """
    blob = (blob or "").strip()
    if not blob:
        return {"ok": False, "error": "paste a token or the signin response"}

    token = email = uid = None
    # 1) JSON (the whole signin response, possibly wrapped in {"data": {...}}).
    try:
        obj = json.loads(blob)
        if isinstance(obj, dict):
            src = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            token = src.get("token") or src.get("access_token") or obj.get("token")
            email = src.get("email") or obj.get("email")
            uid = src.get("id") or src.get("user_id") or obj.get("id")
    except Exception:
        pass
    # 2) Otherwise (raw token / header / cURL): pull the first JWT-looking substring.
    if not token:
        m = _JWT_RE.search(blob)
        token = m.group(0) if m else None
    if not token:
        return {"ok": False, "error": "couldn't find a JWT token in what you pasted"}

    payload = jwt_payload(token)
    uid = uid or payload.get("id") or payload.get("user_id") or ""
    if not uid:
        return {"ok": False, "error": "that doesn't look like a valid chat.z.ai token (no user id claim)"}
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp and exp < time.time():
        return {"ok": False, "error": "that token has expired — grab a fresh one"}
    email = (email or payload.get("email") or payload.get("name")
             or (f"token-{str(uid)[:8]}" if uid else "pasted-token"))

    acct = db.add_token_account(str(email), token, str(uid), note)
    return {"ok": True, "account_id": acct["id"], "email": acct["email"]}

SIGNIN_URL_FRAGMENT = "/api/v1/auths/signin"


def _token_needs_refresh(acct: dict[str, Any]) -> bool:
    """True when the account's stored token is within 10 minutes of its exp
    (or already past it). Guest/no-exp tokens never need a refresh."""
    tok = acct.get("token") or ""
    if not tok or not acct.get("password"):
        return False  # token-only accounts (no creds) can't re-login
    try:
        exp = jwt_payload(tok).get("exp")
        if isinstance(exp, (int, float)) and exp:
            return exp - time.time() < 600
    except Exception:
        pass
    return False
LOGIN_PAGE = f"{settings.upstream_base}/auth"
# Login page + slider were reverse-engineered on a DESKTOP layout; the captured
# token works for any later UA. Headless works for both auto-solve and screenshots.
LOGIN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_CHROMIUM_ARGS = [
    "--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage",
    "--disable-gpu", "--disable-background-networking",
    "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding", "--no-first-run", "--disable-extensions",
    "--disable-features=Translate,OptimizationHints,MediaRouter", "--mute-audio",
    "--disable-blink-features=AutomationControlled",
]


class AccountManager:
    """Owns the registered-token pool and the on-demand login browser."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None  # active login page (for screenshot / drag during manual solve)
        self._login_lock = asyncio.Lock()
        self.login_state: dict[str, Any] = {"active": False}
        self._rr = 0
        self._login_task = None  # handle to the running login task (for Stop/abort)
        self._manual = False                 # True => human controls this login (auto paused)
        self._login_wake = asyncio.Event()   # nudges the login loop on control changes
        self._auto_task = None               # in-flight auto-solver task (cancelled on Manual)
        self._slide_origin = None            # (x,y) of the slider handle at rest (live drag)
        self._slide_travel = 260.0           # px the handle can travel (live drag)

    # ---- token pool -------------------------------------------------------
    def next_token(self) -> Optional[tuple[str, str]]:
        accts = db.active_accounts()
        if not accts:
            return None
        # Prefer accounts whose token is NOT near expiry (z.ai registered
        # tokens expire after 1h since 2026-11). near-expiry ones go last so
        # the re-login task has time to refresh them before they 401.
        def _sort_key(a):
            try:
                pl = jwt_payload(a["token"] or "")
                exp = pl.get("exp")
                if isinstance(exp, (int, float)) and exp:
                    return (1 if exp - time.time() < 600 else 0, a.get("last_used") or 0)
            except Exception:
                pass
            return (0, a.get("last_used") or 0)
        accts.sort(key=_sort_key)
        acct = accts[0]
        if _token_needs_refresh(acct):
            # fire-and-forget re-login; this request uses the token anyway —
            # it usually still works for a few more minutes.
            self._schedule_relogin(acct["id"])
        db.mark_used(acct["id"])
        return acct["token"], (acct["user_id"] or jwt_payload(acct["token"]).get("id", ""))

    def report_dead(self, token: str) -> None:
        for acct in db.list_accounts():
            if acct["token"] == token:
                db.update_account(acct["id"], status="dead",
                                  fail_count=(acct["fail_count"] or 0) + 1)
                break

    def report_error(self, token: str, error: str = "") -> None:
        try:
            for acct in db.list_accounts():
                if acct["token"] == token:
                    db.report_account_error(acct["id"], error)
                    threshold = int(db.get_setting("auto_pause_threshold", "5") or "5")
                    updated = db.get_account(acct["id"]) or {}
                    if (updated.get("consecutive_errors") or 0) >= threshold:
                        db.pause_account(acct["id"])
                    break
        except Exception:
            pass

    def report_success(self, token: str) -> None:
        try:
            for acct in db.list_accounts():
                if acct["token"] == token:
                    db.account_served(acct["id"])  # total_requests++ + streak reset
                    break
        except Exception:
            pass

    def pause_account(self, account_id: int) -> None:
        db.pause_account(account_id)

    def resume_account(self, account_id: int) -> None:
        db.resume_account(account_id)

    def _schedule_relogin(self, account_id: int) -> None:
        """Queue a background re-login for an account whose token is near
        expiry (1h z.ai tokens, 2026-11+). One in-flight re-login per account;
        failures back off to the next next_token() that notices it again."""
        if account_id in self._relogin_inflight:
            return
        acct = db.get_account(account_id)
        if not acct or not acct.get("password"):
            return  # token-only account — nothing to re-login with
        self._relogin_inflight.add(account_id)

        async def _run() -> None:
            try:
                res = await self.login_account(account_id)
                if res.get("ok"):
                    logger.info("auto re-login ok for account %s", account_id)
            except Exception:
                pass
            finally:
                self._relogin_inflight.discard(account_id)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_run())
        except RuntimeError:
            self._relogin_inflight.discard(account_id)

    def pool_summary(self) -> dict[str, int]:
        accts = db.list_accounts()
        return {
            "total": len(accts),
            "active": sum(1 for a in accts if a["status"] == "active"),
            "dead": sum(1 for a in accts if a["status"] == "dead"),
            "new": sum(1 for a in accts if a["status"] == "new"),
        }

    # ---- browser (on-demand, headless) ------------------------------------
    async def _ensure_browser(self):
        from playwright.async_api import async_playwright

        if self._browser is not None:
            return self._browser
        self._pw = await async_playwright().start()
        # route the login through the configured proxy (Webshare etc.) when enabled, so
        # the slider captcha is solved from a clean IP instead of the host's datacenter IP.
        proxy = proxy_manager.playwright_proxy()
        if proxy:
            self.login_state["proxy"] = f"{proxy['server']}"
        self._browser = await self._pw.chromium.launch(
            headless=True, args=_CHROMIUM_ARGS, proxy=proxy)
        return self._browser

    async def stop_login(self) -> dict[str, Any]:
        """Abort an in-progress login: cancel the task, tear down the browser, reset
        state. Safe to call anytime (no-op if nothing is running)."""
        aid = self.login_state.get("account_id")
        task = self._login_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self._close_browser()
        self._login_task = None
        if aid:
            acct = db.get_account(aid)
            if acct and acct.get("status") == "logging_in":
                db.update_account(aid, status="active" if acct.get("token") else "new")
        self.login_state = {"active": False, "stage": "stopped"}
        return {"ok": True, "message": "login stopped"}

    async def login_account(self, account_id: int) -> dict[str, Any]:
        self._login_task = asyncio.current_task()
        acct = db.get_account(account_id)
        if not acct:
            return {"ok": False, "message": "account not found"}
        async with self._login_lock:
            self._manual = False
            self._login_wake.clear()
            self.login_state = {"active": True, "account_id": account_id, "email": acct["email"],
                                "stage": "starting", "needs_human": False, "manual": False}
            db.update_account(account_id, status="logging_in")
            try:
                return await self._do_login(acct)
            except Exception as e:  # noqa: BLE001
                db.update_account(account_id, status="new")
                self.login_state = {"active": False, "error": str(e)}
                return {"ok": False, "message": f"login error: {e}"}
            finally:
                self.login_state["active"] = False
                await self._close_browser()  # dpsk-way: free the browser after each login

    async def _do_login(self, acct: dict[str, Any]) -> dict[str, Any]:
        browser = await self._ensure_browser()
        context = await browser.new_context(
            user_agent=LOGIN_UA, locale="en-US", viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        self._context, self._page = context, page
        captured: dict[str, Any] = {}
        done = asyncio.Event()

        async def on_response(resp):
            if SIGNIN_URL_FRAGMENT in resp.url and resp.status == 200:
                try:
                    data = await resp.json()
                    if data.get("token"):
                        captured.update(data)
                        done.set()
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            self.login_state["stage"] = "loading login page"
            await page.goto(LOGIN_PAGE, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(2000)

            self.login_state["stage"] = "opening login form"
            await self._open_login_form(page)
            await self._prefill_credentials(page, acct["email"], acct["password"])

            self.login_state["stage"] = "submitting (triggers captcha)"
            await self._submit_login(page)
            await page.wait_for_timeout(2500)

            # Interactive loop: AUTO by default; on failure (or when the user flips
            # the Manual toggle) hand control to the human. Only ONE party drives the
            # mouse at a time — the loop runs the auto-solver only while not manual,
            # and the drag/click endpoints are rejected unless manual — so they never
            # race. `done` fires the instant the signin response yields a token.
            deadline = time.monotonic() + settings.login_timeout
            while not done.is_set() and time.monotonic() < deadline:
                if not self._manual:
                    self.login_state.update(stage="auto-solving the captcha…", needs_human=False)
                    self._auto_task = asyncio.ensure_future(self._try_auto_solver(page))
                    try:
                        solved = await self._auto_task
                    except asyncio.CancelledError:
                        if self._auto_task is not None and self._auto_task.cancelled():
                            solved = False  # auto-solver cancelled by the Manual toggle
                        else:
                            raise           # the whole login was cancelled (Stop) — propagate
                    finally:
                        self._auto_task = None
                    try:
                        await page.mouse.up()  # release any button a cancelled drag left held
                    except Exception:
                        pass
                    if done.is_set():
                        break
                    if solved and not self._manual:
                        await self._submit_login(page)
                        try:
                            await asyncio.wait_for(done.wait(), timeout=6)
                            break
                        except asyncio.TimeoutError:
                            pass
                    if not done.is_set() and not self._manual:
                        # auto couldn't finish it — switch to manual and wait for the human
                        self._manual = True
                        self.login_state.update(
                            manual=True, needs_human=True,
                            stage="auto couldn't solve — Manual: drag the piece into the gap, then Sign in (or Switch to Auto)")
                else:
                    self.login_state.update(manual=True, needs_human=True)
                    self._login_wake.clear()
                    waiters = [asyncio.ensure_future(done.wait()),
                               asyncio.ensure_future(self._login_wake.wait())]
                    try:
                        await asyncio.wait(waiters, timeout=5, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for w in waiters:
                            w.cancel()

            if not done.is_set():
                return {"ok": False, "message": "timed out / stopped waiting for login"}

            token = captured["token"]
            uid = captured.get("id") or jwt_payload(token).get("id", "")
            db.update_account(acct["id"], token=token, user_id=uid, status="active",
                              last_login=time.time(), fail_count=0)
            self.login_state["stage"] = "success"
            return {"ok": True, "message": f"logged in {acct['email']}", "user_id": uid}
        finally:
            try:
                await context.close()
            except Exception:
                pass
            self._context = self._page = None

    async def _open_login_form(self, page) -> None:
        email_sel = "input[type='email'], input[name='email'], input[autocomplete='username']"
        for _ in range(2):
            if await page.query_selector(email_sel):
                return
            for sel in ("button:has-text('Continue with Email')", "text=Continue with Email",
                        "button:has-text('Sign in')", "text=Sign in", "text=Log in"):
                try:
                    el = await page.query_selector(sel)
                    if el:
                        await el.click()
                        await page.wait_for_timeout(1200)
                        break
                except Exception:
                    continue

    async def _prefill_credentials(self, page, email: str, password: str) -> None:
        for sel in ('input[type="email"]', 'input[name="email"]', 'input[autocomplete="username"]',
                    'input[placeholder*="mail" i]'):
            try:
                el = await page.query_selector(sel)
                if el:
                    await el.fill(email)
                    break
            except Exception:
                continue
        for sel in ('input[type="password"]', 'input[name="password"]',
                    'input[autocomplete="current-password"]'):
            try:
                el = await page.query_selector(sel)
                if el:
                    await el.fill(password)
                    break
            except Exception:
                continue

    async def _try_auto_solver(self, page) -> bool:
        try:
            from .slider_solver import solve_slider
        except Exception:
            return False

        def _log(*a):
            self.login_state["solver"] = " ".join(str(x) for x in a)
        try:
            return bool(await solve_slider(page, max_attempts=6, log=_log))
        except Exception as e:  # noqa: BLE001
            self.login_state["solver"] = f"auto-solver error: {e}"
            return False

    async def _submit_login(self, page) -> None:
        for sel in ('button[type="submit"]', 'button:has-text("Sign in")',
                    'button:has-text("Log in")', 'button:has-text("Continue")',
                    'button:has-text("登录")'):
            try:
                el = await page.query_selector(sel)
                if el:
                    await el.click()
                    return
            except Exception:
                continue

    # ---- manual screenshot panel (dpsk-style, used as fallback) -----------
    async def screenshot(self) -> Optional[bytes]:
        if self._page is None:
            return None
        try:
            return await self._page.screenshot(type="jpeg", quality=50, full_page=False)
        except Exception:
            return None

    async def drag(self, x1: float, y1: float, x2: float, y2: float, steps: int = 25) -> None:
        if self._page is None:
            raise RuntimeError("no active login page")
        if not self._manual:
            raise RuntimeError("turn on Manual mode first")
        await self._page.mouse.move(x1, y1)
        await self._page.mouse.down()
        for i in range(1, steps + 1):
            await self._page.mouse.move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
            await asyncio.sleep(0.012)
        await self._page.mouse.up()

    async def click(self, x: float, y: float) -> None:
        if self._page is None:
            raise RuntimeError("no active login page")
        if not self._manual:
            raise RuntimeError("turn on Manual mode first")
        await self._page.mouse.click(x, y)

    async def submit(self) -> None:
        if self._page is not None:
            await self._submit_login(self._page)

    # ---- live manual slider bar (dashboard <input range> -> real handle) --
    async def slide_geometry(self) -> dict[str, Any]:
        """Locate the slider handle/track and return its on-screen geometry so the
        dashboard can map a 0..1 bar fraction onto real handle travel."""
        if self._page is None:
            return {"ok": False, "error": "no active login page"}
        try:
            await _ss._open_slider(self._page, lambda *a: None)
            _, _, handle = await _ss._discover_in_frames(self._page, _ss._HANDLE_SELECTORS)
            _, _, track = await _ss._discover_in_frames(self._page, _ss._TRACK_SELECTORS)
            if handle is None:
                return {"ok": False, "error": "slider handle not visible yet"}
            hb = await handle.bounding_box()
            tb = await track.bounding_box() if track else None
            travel = (tb["width"] - hb["width"]) if tb else 260.0
            return {"ok": True, "travel": max(40.0, travel),
                    "handle": {"x": hb["x"], "y": hb["y"], "w": hb["width"], "h": hb["height"]}}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    async def slide_start(self) -> dict[str, Any]:
        """Grab the handle: switch to manual (cancelling auto), press the mouse down on
        the handle, and remember its origin so subsequent moves are relative."""
        if self._page is None:
            return {"ok": False, "error": "no active login page"}
        self.set_manual(True)  # human takes the wheel; auto-solver is cancelled
        geo = await self.slide_geometry()
        if not geo.get("ok"):
            return geo
        h = geo["handle"]
        self._slide_origin = (h["x"] + h["w"] / 2.0, h["y"] + h["h"] / 2.0)
        self._slide_travel = geo["travel"]
        await self._page.mouse.move(*self._slide_origin, steps=2)
        await self._page.mouse.down()
        return {"ok": True, "travel": self._slide_travel}

    async def slide_move(self, fraction: float) -> dict[str, Any]:
        """Move the held handle to `fraction` (0..1) of its travel, mirroring the
        dashboard bar. Real mouse motion -> the Aliyun SDK sees a genuine drag."""
        if self._page is None or self._slide_origin is None:
            return {"ok": False, "error": "slide not started"}
        try:
            f = max(0.0, min(1.0, float(fraction)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad fraction"}
        ox, oy = self._slide_origin
        await self._page.mouse.move(ox + f * self._slide_travel, oy + random.uniform(-0.6, 0.6))
        return {"ok": True}

    async def slide_end(self) -> dict[str, Any]:
        """Release the handle. The captcha validates on mouse-up; mirror the auto path
        and (best-effort) fire the signin so the token is captured if it passed."""
        if self._page is None:
            return {"ok": False, "error": "no active login page"}
        try:
            await self._page.mouse.up()
        except Exception:
            pass
        self._slide_origin = None
        await asyncio.sleep(1.2)
        try:
            await self._submit_login(self._page)
        except Exception:
            pass
        return {"ok": True}

    def set_manual(self, on: bool) -> dict[str, Any]:
        """Toggle manual control for the current login. on=True pauses the auto-solver
        and hands the page to the human; on=False resumes auto."""
        self._manual = bool(on)
        self.login_state["manual"] = self._manual
        self.login_state["needs_human"] = self._manual
        if self._manual and self._auto_task is not None and not self._auto_task.done():
            self._auto_task.cancel()  # stop the auto-solver immediately
        self._login_wake.set()
        return {"ok": True, "manual": self._manual}

    async def refresh_puzzle(self) -> dict[str, Any]:
        """Click the captcha's refresh control to get a fresh puzzle (clears a
        'verification error' / expired slider)."""
        if self._page is None:
            return {"ok": False, "error": "no active login page"}
        try:
            for sel in ("#aliyunCaptcha-btn-refresh", "[class*=refresh i]"):
                el = await self._page.query_selector(sel)
                if el:
                    await el.click()
                    await self._page.wait_for_timeout(1000)
                    return {"ok": True}
            return {"ok": False, "error": "refresh button not found"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    # ---- teardown ---------------------------------------------------------
    async def _close_browser(self) -> None:
        # Each step in its OWN try/except: a dead context raising on close must
        # not skip browser.close()/pw.stop() — that was the zombie-Chromium leak
        # that piled up processes across successive logins and starved the box
        # (the "white browser" symptom on the Nth login).
        for closer in (
            lambda: self._context and self._context.close(),
            lambda: self._browser and self._browser.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                res = closer()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        self._context = self._page = self._browser = self._pw = None

    async def aclose(self) -> None:
        await self._close_browser()


account_manager = AccountManager()
