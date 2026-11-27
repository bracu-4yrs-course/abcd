#!/usr/bin/env python3
"""
slider_selftest.py
==================

End-to-end self-test for :func:`glm2api.slider_solver.solve_slider` against the live
chat.z.ai login slide-puzzle captcha (Aliyun PUZZLE, SceneId ``36qgs6xb``).

What it does
------------
1. Launches headless chromium (Playwright; cached chromium under ~/.cache/ms-playwright).
2. Navigates to https://chat.z.ai and opens the login form.
3. Fills the throwaway test account, submits, and waits for the Aliyun slider to render.
4. Calls :func:`solve_slider` to drag the piece into the gap.
5. Intercepts ``/api/v1/auths/signin`` and reports whether it returned a token.
6. Reports the on-screen selectors discovered and dumps screenshots to /tmp for triage.

Run::

    /home/damnu/glm2api/.venv/bin/python slider_selftest.py [--headful]

Throwaway test account (email == password by design):
    xbpqou1669@globalcampus.edu.pl
"""

import asyncio
import json
import sys
import time

from playwright.async_api import async_playwright

from glm2api.slider_solver import solve_slider, _dump_candidate_classes

EMAIL = "xbpqou1669@globalcampus.edu.pl"
PASSWORD = "xbpqou1669@globalcampus.edu.pl"
LOGIN_URL = "https://chat.z.ai/auth"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def log(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


async def _try_open_login(page):
    """Best-effort: get the login form (email+password) visible on screen."""
    # chat.z.ai's /auth shows social buttons + "Continue with Email"; click that to
    # reveal the email/password form. Fall back to other login affordances.
    candidates = [
        "text=Continue with Email", "button:has-text('Continue with Email')",
        "text=Sign in", "text=Log in", "text=Sign In", "text=Login",
        "button:has-text('Sign in')",
    ]
    # Look for an email field; if absent, try clicking a login link.
    for _ in range(2):
        email = await page.query_selector("input[type='email'], input[name='email'], input[autocomplete='username']")
        if email:
            return email
        for sel in candidates:
            try:
                el = await page.query_selector(sel)
                if el:
                    await el.click()
                    await page.wait_for_timeout(1200)
                    break
            except Exception:
                continue
    return await page.query_selector("input[type='email'], input[name='email'], input[autocomplete='username']")


async def main(headful: bool):
    signin_result = {"status": None, "body": None, "token": None}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=not headful,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled",
                  "--disable-dev-shm-usage"],
        )
        ctx = await browser.new_context(user_agent=UA, locale="en-US",
                                        viewport={"width": 1280, "height": 900})
        page = await ctx.new_page()

        # Intercept the signin response.
        async def on_response(resp):
            if "/api/v1/auths/signin" in resp.url:
                signin_result["status"] = resp.status
                try:
                    body = await resp.json()
                except Exception:
                    try:
                        body = await resp.text()
                    except Exception:
                        body = "<unreadable>"
                signin_result["body"] = body
                if isinstance(body, dict):
                    signin_result["token"] = body.get("token") or body.get("access_token")
                log(f"signin response {resp.status}: token={'YES' if signin_result['token'] else 'no'}")

        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        log(f"navigating to {LOGIN_URL}")
        try:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            log(f"navigation issue: {e}")
        await page.wait_for_timeout(2500)

        log("locating login form ...")
        email_el = await _try_open_login(page)
        if not email_el:
            log("ERROR: could not find email input. Dumping page state.")
            await _dump_candidate_classes(page, log)
            await page.screenshot(path="/tmp/slider_noform.png")
            log("screenshot -> /tmp/slider_noform.png")
            await browser.close()
            return _report(signin_result, selectors={})

        pwd_el = await page.query_selector(
            "input[type='password'], input[name='password'], input[autocomplete='current-password']")
        log(f"form found: email={bool(email_el)} password={bool(pwd_el)}")

        await email_el.fill(EMAIL)
        if pwd_el:
            await pwd_el.fill(PASSWORD)
        await page.wait_for_timeout(400)

        # Submit to trigger the captcha.
        submit = await page.query_selector(
            "button[type='submit'], button:has-text('Sign in'), button:has-text('Log in'), "
            "button:has-text('Continue')")
        if submit:
            log("clicking submit to trigger captcha ...")
            await submit.click()
        else:
            log("no submit button found; pressing Enter")
            await email_el.press("Enter")

        # Wait for the Aliyun captcha / slider to appear.
        log("waiting for captcha/slider to render ...")
        await page.wait_for_timeout(3500)
        await page.screenshot(path="/tmp/slider_before.png")
        log("pre-solve screenshot -> /tmp/slider_before.png")
        await _dump_candidate_classes(page, log)

        # Attempt the solve.
        ok = await solve_slider(page, log=log, max_attempts=6)
        log(f"solve_slider returned: {ok}")

        # After the captcha passes, click "Sign in" to actually submit and hit
        # /api/v1/auths/signin (the captcha solve and the form submit are separate).
        if ok:
            log("captcha passed; clicking Sign in to submit ...")
            submit2 = await page.query_selector(
                "button[type='submit'], button:has-text('Sign in'), button:has-text('Log in')")
            if submit2:
                await submit2.click()
            else:
                await email_el.press("Enter")

        await page.wait_for_timeout(4000)
        await page.screenshot(path="/tmp/slider_after.png")
        log("post-solve screenshot -> /tmp/slider_after.png")

        await browser.close()

    return _report(signin_result, selectors={"see": "logged above"}, solved=ok)


def _report(signin_result, selectors, solved=None):
    print("\n" + "=" * 60)
    print("SLIDER SELF-TEST REPORT")
    print("=" * 60)
    print(f"solve_slider returned : {solved}")
    print(f"signin HTTP status    : {signin_result['status']}")
    tok = signin_result["token"]
    print(f"signin returned token : {'YES (' + tok[:24] + '...)' if tok else 'NO'}")
    if signin_result["body"] is not None and not tok:
        b = signin_result["body"]
        print(f"signin body           : {json.dumps(b)[:400] if isinstance(b, dict) else str(b)[:400]}")
    print("=" * 60)
    return bool(tok)


if __name__ == "__main__":
    headful = "--headful" in sys.argv
    result = asyncio.run(main(headful))
    sys.exit(0 if result else 1)
